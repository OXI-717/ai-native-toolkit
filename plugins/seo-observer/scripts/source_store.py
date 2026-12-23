#!/usr/bin/env python3
"""Immutable, SHA-256 deduplicated source store shared by evidence skills.

One contract, vendored byte-identically into every skill that uses it (a parity
test in the private monorepo keeps the copies equal; edit them together).

Layout of a store directory (conventionally ``<artifact-root>/sources/``)::

    sources/
      manifest.json          # atomic, schema_version 1
      <sha256><suffix>       # read-only blobs, content addressed
      .manifest.lock         # advisory lock for concurrent writers

Invariants:

* a blob is never rewritten: same bytes deduplicate, a different body under an
  already used ``source_id`` is refused;
* a read error, empty input, timeout or unavailable source is recorded as
  ``unavailable`` with a reason and is never treated as an empty or zero source;
* a missing or corrupt manifest is an error, never an empty store.

Exit codes: 0 ok, 1 verification/lint problems found, 2 error or refusal.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DESCRIPTION = "Immutable, SHA-256 deduplicated source store shared by evidence skills."
SCHEMA_VERSION = 1
MANIFEST_NAME = "manifest.json"
LOCK_NAME = ".manifest.lock"
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,12}$")
CLAIM_STATUSES = ("source_fact", "stakeholder_statement", "hypothesis", "verified_result")
CLAIM_TAG_RE = re.compile(r"\[(FACT|STAKEHOLDER|HYPOTHESIS|VERIFIED)\b([^\]]*)\]")
MIN_SHA_PREFIX = 12


class SourceStoreError(Exception):
    """Integrity, read or refusal error. Never degrade it into an empty result."""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()  # noqa: UP017 - stays runnable on Python 3.9


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_sha256(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(text.encode("utf-8"))


def empty_manifest() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "hash": "sha256",
        "entries": {},
        "ids": {},
        "failures": [],
        "seq": 0,
        "latest": {},
    }


def _blob_names(sources_dir: Path) -> list[str]:
    """Every non-hidden entry except the manifest, including symlinks and dirs."""
    if not sources_dir.is_dir():
        return []
    return sorted(p.name for p in sources_dir.iterdir() if not p.name.startswith(".") and p.name != MANIFEST_NAME)


def is_safe_blob_name(rel: object) -> bool:
    """A blob path must be a plain file name inside sources/ (no traversal)."""
    return (
        isinstance(rel, str)
        and bool(rel)
        and rel not in (".", "..")
        and "/" not in rel
        and "\\" not in rel
        and Path(rel).name == rel
    )


def checked_blob_path(sources_dir: Path, rel: object) -> Path:
    """Resolve a manifest path to a regular, non-symlink file name in sources/."""
    if not is_safe_blob_name(rel):
        raise SourceStoreError(f"manifest path {rel!r} is not a plain file name inside sources/; refusing")
    blob = sources_dir / str(rel)
    if blob.is_symlink():
        raise SourceStoreError(f"{blob}: blob is a symlink; refusing")
    return blob


def read_manifest_bytes(sources_dir: Path) -> tuple[bytes | None, dict[str, Any]]:
    """Read manifest.json once and parse exactly those bytes.

    Callers that hash the manifest must use the returned bytes, never a second
    read: an atomic replace in between would pair one manifest with another hash.
    Absence is only valid for a store with no blobs.
    """
    path = sources_dir / MANIFEST_NAME
    if not path.exists():
        if _blob_names(sources_dir):
            raise SourceStoreError(f"{path}: manifest missing while blobs exist; refusing to treat store as empty")
        return None, empty_manifest()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SourceStoreError(f"{path}: cannot read manifest ({type(exc).__name__}: {exc})") from exc
    return raw, parse_manifest(raw, path)


def load_manifest(sources_dir: Path) -> dict[str, Any]:
    return read_manifest_bytes(sources_dir)[1]


def parse_manifest(raw: bytes, path: Path) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise SourceStoreError(f"{path}: cannot read manifest ({type(exc).__name__}: {exc})") from exc
    except json.JSONDecodeError as exc:
        raise SourceStoreError(f"{path}: corrupt manifest ({exc}); refusing to treat store as empty") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise SourceStoreError(f"{path}: unsupported manifest schema")
    for key, kind in (("entries", dict), ("ids", dict), ("failures", list)):
        if not isinstance(data.get(key), kind):
            raise SourceStoreError(f"{path}: manifest field {key!r} is malformed")
    # Stores written before attempt tracking have no seq/latest: start them empty.
    data.setdefault("seq", 0)
    data.setdefault("latest", {})
    if not isinstance(data["seq"], int) or not isinstance(data["latest"], dict):
        raise SourceStoreError(f"{path}: manifest attempt tracking is malformed")
    return data


def note_attempt(manifest: dict[str, Any], source_id: str, attempt: dict[str, Any]) -> int:
    """Record the newest attempt for ``source_id``; the latest attempt decides availability."""
    seq = int(manifest["seq"]) + 1
    manifest["seq"] = seq
    manifest["latest"][source_id] = {**attempt, "seq": seq, "at": utc_now()}
    return seq


def _fsync_dir(directory: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, *, exclusive: bool, mode: int = 0o644) -> None:
    """Write via a temp file in the same directory.

    ``exclusive=True`` publishes with ``os.link`` so an existing file is never
    replaced (no-clobber even under races); otherwise ``os.replace`` is used.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    tmp = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        if exclusive:
            try:
                os.link(tmp, path)
            except FileExistsError as exc:
                raise SourceStoreError(f"{path}: already exists; refusing to overwrite") from exc
        else:
            os.replace(tmp, path)
            replaced = True
        _fsync_dir(path.parent)
    finally:
        if not replaced:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()


def write_manifest(sources_dir: Path, manifest: dict[str, Any]) -> None:
    data = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(sources_dir / MANIFEST_NAME, data, exclusive=False)


@contextlib.contextmanager
def store_lock(sources_dir: Path) -> Iterator[None]:
    sources_dir.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX hosts keep single-writer semantics
        yield
        return
    with open(sources_dir / LOCK_NAME, "a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_input(path: str) -> bytes:
    """Read a source; failure raises instead of returning empty bytes."""
    try:
        if path == "-":
            return sys.stdin.buffer.read()
        return Path(path).read_bytes()
    except OSError as exc:
        raise SourceStoreError(f"{path}: read error ({type(exc).__name__}); a read error is not an empty source") from exc


def collector_unavailable_reason(data: bytes, label: str) -> str | None:
    """Validate a collector JSON object; return the reason when it is unavailable."""
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceStoreError(f"{label}: collector output is not valid JSON ({exc}); not a zero result") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("source"), str) or not payload["source"]:
        raise SourceStoreError(f"{label}: collector output must be a JSON object with a 'source' field")
    if payload["source"] == "unavailable":
        reason = payload.get("reason")
        return reason if isinstance(reason, str) and reason.strip() else "unavailable (no reason given)"
    return None


def _clean_id(source_id: str) -> str:
    source_id = source_id.strip()
    if not source_id:
        raise SourceStoreError("source_id must be non-empty")
    return source_id


def ingest_bytes(
    sources_dir: Path,
    data: bytes,
    source_id: str,
    *,
    kind: str = "document",
    suffix: str = "",
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Store ``data`` immutably; deduplicate by SHA-256; refuse id reuse with new content."""
    source_id = _clean_id(source_id)
    if not data and not allow_empty:
        raise SourceStoreError(f"{source_id}: empty content refused; an empty read is not an empty source")
    digest = sha256_bytes(data)
    suffix = suffix if SUFFIX_RE.match(suffix or "") else ""
    with store_lock(sources_dir):
        manifest = load_manifest(sources_dir)
        known = manifest["ids"].get(source_id)
        if known is not None and known != digest:
            raise SourceStoreError(
                f"{source_id}: refusing to overwrite source {known[:12]} with different content "
                f"{digest[:12]}; ingest the new version under a new source_id"
            )
        entry: dict[str, Any] | None = manifest["entries"].get(digest)
        created = entry is None
        if entry is None:
            rel = f"{digest}{suffix}"
            blob = checked_blob_path(sources_dir, rel)
            if blob.exists():
                if sha256_bytes(blob.read_bytes()) != digest:
                    raise SourceStoreError(f"{blob}: unmanifested blob with mismatching content; refusing")
            else:
                atomic_write_bytes(blob, data, exclusive=True, mode=0o444)
            entry = {
                "sha256": digest,
                "path": rel,
                "size": len(data),
                "kind": kind,
                "source_ids": [],
                "first_ingested_at": utc_now(),
            }
            manifest["entries"][digest] = entry
        else:
            blob = checked_blob_path(sources_dir, entry.get("path"))
            if not blob.is_file() or sha256_bytes(blob.read_bytes()) != digest:
                raise SourceStoreError(f"{blob}: stored blob is missing or tampered; refusing to deduplicate")
        if source_id not in entry["source_ids"]:
            entry["source_ids"] = sorted([*entry["source_ids"], source_id])
        manifest["ids"][source_id] = digest
        note_attempt(manifest, source_id, {"status": "available", "sha256": digest})
        write_manifest(sources_dir, manifest)
    return {
        "sha256": digest,
        "path": f"{sources_dir.name}/{entry['path']}",
        "source_id": source_id,
        "created": created,
        "deduplicated": not created,
        "availability": "available",
    }


def record_unavailable(sources_dir: Path, source_id: str, reason: str, *, kind: str = "document") -> dict[str, Any]:
    """Append an unavailable attempt (read error, timeout, provider down)."""
    source_id = _clean_id(source_id)
    reason = reason.strip()
    if not reason:
        raise SourceStoreError(f"{source_id}: an unavailable source needs a reason")
    with store_lock(sources_dir):
        manifest = load_manifest(sources_dir)
        seq = note_attempt(manifest, source_id, {"status": "unavailable", "reason": reason, "kind": kind})
        record = {"source_id": source_id, "reason": reason, "kind": kind, "recorded_at": utc_now(), "seq": seq}
        manifest["failures"].append(record)
        write_manifest(sources_dir, manifest)
    return {"source_id": source_id, "reason": reason, "kind": kind, "availability": "unavailable"}


def ingest_path(
    sources_dir: Path,
    path: str,
    source_id: str,
    *,
    kind: str = "document",
    collector_json: bool = False,
    allow_empty: bool = False,
) -> dict[str, Any]:
    data = read_input(path)
    suffix = Path(path).suffix if path != "-" else ""
    if collector_json:
        if not data:
            raise SourceStoreError(f"{path}: empty collector output; not a zero result")
        reason = collector_unavailable_reason(data, path)
        if reason is not None:
            return record_unavailable(sources_dir, source_id, reason, kind="collector")
        kind = "collector" if kind == "document" else kind
    return ingest_bytes(sources_dir, data, source_id, kind=kind, suffix=suffix, allow_empty=allow_empty)


def verify_store(sources_dir: Path, manifest: dict[str, Any] | None = None) -> list[str]:
    """Return integrity problems; raise when the manifest itself is unusable."""
    if manifest is None:
        manifest = load_manifest(sources_dir)
    problems: list[str] = []
    listed: set[str] = set()
    for digest, entry in sorted(manifest["entries"].items()):
        rel = entry.get("path", "")
        if not SHA_RE.match(digest) or not is_safe_blob_name(rel):
            problems.append(f"{digest[:12]}: malformed manifest entry (path {rel!r} must be a plain file name)")
            continue
        listed.add(rel)
        blob = sources_dir / rel
        if blob.is_symlink():
            problems.append(f"{rel}: blob is a symlink")
            continue
        try:
            actual = sha256_bytes(blob.read_bytes())
        except OSError as exc:
            problems.append(f"{rel}: read error ({type(exc).__name__})")
            continue
        if actual != digest:
            problems.append(f"{rel}: sha256 mismatch (manifest {digest[:12]}, file {actual[:12]})")
    for source_id, digest in sorted(manifest["ids"].items()):
        if digest not in manifest["entries"]:
            problems.append(f"{source_id}: id points to unknown blob {str(digest)[:12]}")
    for name in _blob_names(sources_dir):
        entry_path = sources_dir / name
        if entry_path.is_symlink():
            if name not in listed:
                problems.append(f"{name}: symlink inside sources/")
        elif not entry_path.is_file():
            problems.append(f"{name}: unexpected non-file entry inside sources/")
        elif name not in listed:
            problems.append(f"{name}: blob not listed in manifest")
    return problems


def currently_unavailable(manifest: dict[str, Any]) -> list[dict[str, str]]:
    """Ids whose most recent attempt failed, even if older bytes are stored.

    A stored blob stays immutable as history, but a fresh read error or timeout
    must not be hidden behind it. Ids without a recorded attempt (legacy
    manifests) fall back to: failed and never stored.
    """
    result: dict[str, dict[str, str]] = {}
    latest: dict[str, Any] = manifest["latest"]
    for record in manifest["failures"]:
        source_id = record.get("source_id")
        if source_id in latest or source_id in manifest["ids"]:
            continue
        result[source_id] = {
            "source_id": source_id,
            "reason": record.get("reason", ""),
            "kind": record.get("kind", "document"),
        }
    for source_id, attempt in latest.items():
        if isinstance(attempt, dict) and attempt.get("status") == "unavailable":
            result[source_id] = {
                "source_id": source_id,
                "reason": attempt.get("reason", ""),
                "kind": attempt.get("kind", "document"),
            }
    return [result[key] for key in sorted(result)]


def snapshot(sources_dir: Path, *, path_prefix: str | None = None) -> dict[str, Any]:
    """Full snapshot of the store: every blob plus the verbatim manifest.

    Taken under the store lock from one read of manifest.json: the manifest,
    the verified blobs and ``manifest_sha256`` all describe the same version,
    so a concurrent ingest cannot slip a source past the freshness check.
    """
    with store_lock(sources_dir):
        raw, manifest = read_manifest_bytes(sources_dir)
        problems = verify_store(sources_dir, manifest)
        if problems:
            raise SourceStoreError("source store failed verification: " + "; ".join(problems))
    manifest_sha = sha256_bytes(raw) if raw is not None else None
    prefix = sources_dir.name if path_prefix is None else path_prefix
    entries = [
        {
            "sha256": digest,
            "path": f"{prefix}/{entry['path']}" if prefix else entry["path"],
            "size": entry.get("size"),
            "kind": entry.get("kind"),
            "source_ids": list(entry.get("source_ids", [])),
        }
        for digest, entry in sorted(manifest["entries"].items())
    ]
    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "manifest_sha256": manifest_sha,
        "manifest": manifest,
        "entries": entries,
        "unavailable": currently_unavailable(manifest),
    }
    body["snapshot_sha256"] = canonical_sha256(body)
    return body


def lint_claims(text: str, manifest: dict[str, Any]) -> dict[str, Any]:
    """Check claim-status tags; a source fact must resolve to one stored source."""
    counts = dict.fromkeys(CLAIM_STATUSES, 0)
    problems: list[str] = []
    digests = list(manifest["entries"])
    for match in CLAIM_TAG_RE.finditer(text):
        tag, rest = match.group(1), match.group(2).strip()
        line = text.count("\n", 0, match.start()) + 1
        if tag == "FACT":
            counts["source_fact"] += 1
            ref = rest[4:].strip() if rest.startswith("src:") else ""
            if len(ref) < MIN_SHA_PREFIX or not re.fullmatch(r"[0-9a-f]+", ref):
                problems.append(f"line {line}: source fact needs src:<sha256 prefix >= {MIN_SHA_PREFIX}>")
                continue
            hits = [d for d in digests if d.startswith(ref)]
            if len(hits) != 1:
                problems.append(f"line {line}: source fact src:{ref} matches {len(hits)} stored sources")
        elif tag == "STAKEHOLDER":
            counts["stakeholder_statement"] += 1
            if not rest.startswith(":") or not rest[1:].strip():
                problems.append(f"line {line}: stakeholder statement needs a speaker role")
        elif tag == "HYPOTHESIS":
            counts["hypothesis"] += 1
        else:
            counts["verified_result"] += 1
            if not rest.startswith(":") or not rest[1:].strip():
                problems.append(f"line {line}: verified result needs the check that verified it")
    return {"counts": counts, "problems": problems}


def emit(payload: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
    elif isinstance(payload, dict):
        for key, value in payload.items():
            print(f"{key}: {value if not isinstance(value, (dict, list)) else json.dumps(value, ensure_ascii=False)}")
    else:
        print(payload)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--sources-dir", default=argparse.SUPPRESS, help="store directory (…/sources)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON output")
    parser = argparse.ArgumentParser(description=DESCRIPTION, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", parents=[common], help="store a source immutably")
    ingest.add_argument("path", help="file to ingest, or - for stdin")
    ingest.add_argument("--source-id", required=True)
    ingest.add_argument("--kind", default="document")
    ingest.add_argument("--collector-json", action="store_true", help="validate a collector JSON object")
    ingest.add_argument("--allow-empty", action="store_true")
    unavailable = sub.add_parser("record-unavailable", parents=[common], help="record a failed read/timeout")
    unavailable.add_argument("--source-id", required=True)
    unavailable.add_argument("--reason", required=True)
    unavailable.add_argument("--kind", default="document")
    sub.add_parser("verify", parents=[common], help="re-hash every blob against the manifest")
    sub.add_parser("snapshot", parents=[common], help="full snapshot of the store")
    lint = sub.add_parser("lint-claims", parents=[common], help="check claim-status tags in a document")
    lint.add_argument("path")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    sources_value = getattr(args, "sources_dir", None)
    if not sources_value:
        print("error: --sources-dir is required", file=sys.stderr)
        return 2
    sources_dir = Path(sources_value)
    try:
        if args.command == "ingest":
            emit(
                ingest_path(
                    sources_dir, args.path, args.source_id, kind=args.kind,
                    collector_json=args.collector_json, allow_empty=args.allow_empty,
                ),
                as_json,
            )
            return 0
        if args.command == "record-unavailable":
            emit(record_unavailable(sources_dir, args.source_id, args.reason, kind=args.kind), as_json)
            return 0
        if args.command == "verify":
            problems = verify_store(sources_dir)
            emit({"ok": not problems, "problems": problems}, as_json)
            return 1 if problems else 0
        if args.command == "snapshot":
            emit(snapshot(sources_dir), as_json)
            return 0
        text = read_input(args.path).decode("utf-8", errors="replace")
        result = lint_claims(text, load_manifest(sources_dir))
        emit(result, as_json)
        return 1 if result["problems"] else 0
    except SourceStoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
