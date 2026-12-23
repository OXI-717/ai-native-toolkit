#!/usr/bin/env python3
"""Generator -> independent Critic artifact protocol for research-ensemble.

Layout under a research output directory (``--root``)::

    frame.md, frame.meta.json      # shared task frame + its sha256 and Lead thread id
    sources/                       # immutable SHA-256 store (see source_store.py)
    generator/v1.md, v1.meta.json  # append-only Generator revisions
    critic/v1_review.md, ...meta   # append-only Critic reviews, one per revision
    critic/snapshots/<sha>.json    # full sources/ snapshots handed to the Critic
    synthesis.md, final_status.json  # written only by the Lead via ``finalize``

A revision counts as reviewed only when a Critic launched separately from the
Generator reviewed exactly that revision, under the unchanged frame.md, against
a full snapshot of the current sources/, and both launches are verified
(``run_verified`` true): real, distinct child threads of the Lead recorded in
frame.meta.json, re-checked with ``bb thread show`` at every verification.
Anything else - including any run outside BB - is an unreviewed draft.

Trust boundary: revisions, reviews and the final status are written only by the
Lead (``--role lead``; refused when ``RESEARCH_ROLE`` names another role),
from the Lead thread bound in frame.meta.json. Workers hand their drafts to the
Lead and never call these commands. Dropping ``BB_THREAD_ID`` or claiming another
Lead cannot produce ``reviewed``. Residual risk: this is a local CLI running
as the same OS user as the agents, so it offers no protection against
a compromised Lead or any compromised process with direct file-system access,
which can write the files themselves. Full isolation needs a broker on the BB side and is out of
scope here.

Exit codes: 0 ok / reviewed, 1 unreviewed draft or problems found, 2 error or refusal.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import source_store as ss  # pyright: ignore[reportImplicitRelativeImport] - sibling script, path set above

DESCRIPTION = "Generator -> independent Critic artifact protocol for research-ensemble."
ROLE_ENV = "RESEARCH_ROLE"
BANNER = "> **UNREVIEWED DRAFT**"
REVIEWED = "reviewed"
UNREVIEWED = "unreviewed_draft"
VERSION_RE = re.compile(r"^v(\d+)\.md$")
RUN_SOURCES = ("bb-thread", "workflow-step", "agent-task")
BB_SHOW_TIMEOUT_S = 30


def require_lead(args: argparse.Namespace, action: str) -> None:
    env_role = os.environ.get(ROLE_ENV, "").strip()
    if getattr(args, "role", None) != "lead" or (env_role and env_role != "lead"):
        raise ss.SourceStoreError(f"only the Lead may {action}; workers hand their output to the Lead")


def lead_thread() -> str | None:
    return os.environ.get("BB_THREAD_ID", "").strip() or None


def bb_thread_parent(thread_id: str) -> str | None:
    """Return the parent of a BB thread; any doubt is a refusal, never a pass."""
    command = [os.environ.get("BB_CLI", "").strip() or "bb", "thread", "show", thread_id, "--json"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=BB_SHOW_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ss.SourceStoreError(f"cannot verify thread {thread_id} ({type(exc).__name__})") from exc
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ss.SourceStoreError(f"cannot verify thread {thread_id}: bb returned no JSON") from exc
    thread = payload.get("thread") if isinstance(payload, dict) else None
    if result.returncode != 0 or not isinstance(thread, dict) or thread.get("id") != thread_id:
        raise ss.SourceStoreError(f"thread {thread_id} does not exist or cannot be read")
    parent = thread.get("parentThreadId")
    return parent if isinstance(parent, str) else None


def resolve_run(args: argparse.Namespace, role_name: str) -> dict[str, Any]:
    """Validate the launch id of a Generator/Critic run and record where it came from."""
    run_id = args.run_id.strip()
    if not run_id:
        raise ss.SourceStoreError(f"--run-id must identify the {role_name} launch")
    lead = lead_thread()
    source = args.run_source or ("bb-thread" if lead else "agent-task")
    if lead and source != "bb-thread":
        raise ss.SourceStoreError(
            f"BB mode: pass the real child thread id of the {role_name} with --run-source bb-thread"
        )
    if source != "bb-thread":
        return {"run_id": run_id, "run_source": source, "run_verified": False}
    if not lead:
        raise ss.SourceStoreError("--run-source bb-thread needs BB_THREAD_ID of the Lead")
    if run_id == lead:
        raise ss.SourceStoreError(f"the Lead thread cannot act as the {role_name}")
    if bb_thread_parent(run_id) != lead:
        raise ss.SourceStoreError(f"thread {run_id} is not a child thread of the Lead {lead}")
    return {"run_id": run_id, "run_source": source, "run_verified": True}


def frame_meta_path(root: Path) -> Path:
    return root / "frame.meta.json"


def bound_lead(root: Path) -> str | None:
    """Lead thread recorded by write-frame (None when the frame was written outside BB)."""
    meta = read_json(frame_meta_path(root))
    lead = meta.get("lead_thread_id")
    return lead if isinstance(lead, str) and lead else None


def frame_lead(root: Path) -> str | None:
    """Bound Lead, after proving frame.md still matches frame.meta.json."""
    meta = read_json(frame_meta_path(root))
    check_frame(root, meta.get("sha256"), "frame.meta.json")
    return bound_lead(root)


def require_same_lead(root: Path, *, strict_frame: bool = True) -> str | None:
    """Refuse when the current Lead thread is not the one bound when frame.md was written."""
    bound = frame_lead(root) if strict_frame else bound_lead(root)
    current = lead_thread()
    if bound != current:
        raise ss.SourceStoreError(
            f"Lead thread {current or '<none>'} differs from the Lead bound in frame.meta.json ({bound or '<none>'})"
        )
    return bound


def check_frame(root: Path, expected: object, owner: str) -> None:
    frame = root / "frame.md"
    if not frame.is_file():
        raise ss.SourceStoreError(f"frame.md is missing; {owner} is bound to a frame that no longer exists")
    if file_sha(frame) != expected:
        raise ss.SourceStoreError(f"frame.md changed after {owner} was written")


def sources_dir(root: Path) -> Path:
    return root / "sources"


def gen_path(root: Path, version: int) -> Path:
    return root / "generator" / f"v{version}.md"


def gen_meta_path(root: Path, version: int) -> Path:
    return root / "generator" / f"v{version}.meta.json"


def review_path(root: Path, version: int) -> Path:
    return root / "critic" / f"v{version}_review.md"


def review_meta_path(root: Path, version: int) -> Path:
    return root / "critic" / f"v{version}_review.meta.json"


def snapshot_path(root: Path, digest: str) -> Path:
    return root / "critic" / "snapshots" / f"{digest}.json"


def read_text_input(path: str) -> bytes:
    data = ss.read_input(path)
    if not data.strip():
        raise ss.SourceStoreError(f"{path}: empty content refused")
    return data


def write_json_exclusive(path: Path, payload: dict[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    ss.atomic_write_bytes(path, data, exclusive=True, mode=0o444)


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ss.SourceStoreError(f"{path}: missing") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ss.SourceStoreError(f"{path}: unreadable ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise ss.SourceStoreError(f"{path}: expected a JSON object")
    return data


def file_sha(path: Path) -> str:
    try:
        return ss.sha256_bytes(path.read_bytes())
    except OSError as exc:
        raise ss.SourceStoreError(f"{path}: read error ({type(exc).__name__})") from exc


def generator_versions(root: Path) -> list[int]:
    directory = root / "generator"
    if not directory.is_dir():
        return []
    return sorted(int(m.group(1)) for p in directory.iterdir() if (m := VERSION_RE.match(p.name)))


def checked_generator(root: Path, version: int) -> dict[str, Any]:
    """Return generator metadata after proving the revision file is unchanged."""
    if not gen_path(root, version).is_file():
        raise ss.SourceStoreError(f"generator/v{version}.md does not exist")
    meta = read_json(gen_meta_path(root, version))
    if file_sha(gen_path(root, version)) != meta.get("sha256"):
        raise ss.SourceStoreError(f"generator/v{version}.md was modified after it was written (append-only)")
    check_frame(root, meta.get("frame_sha256"), f"generator/v{version}.md")
    return meta


def cmd_write_frame(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    data = read_text_input(args.path)
    frame = root / "frame.md"
    digest = ss.sha256_bytes(data)
    if frame.exists():
        if file_sha(frame) != digest:
            raise ss.SourceStoreError("frame.md already exists with different content; refusing to overwrite")
        return {"path": "frame.md", "sha256": digest, "created": False}
    if generator_versions(root):
        raise ss.SourceStoreError(
            "generator revisions already exist; a missing frame.md cannot be written again after the fact"
        )
    ss.atomic_write_bytes(frame, data, exclusive=True, mode=0o444)
    meta = {"sha256": digest, "lead_thread_id": lead_thread(), "written_at": ss.utc_now()}
    write_json_exclusive(frame_meta_path(root), meta)
    return {"path": "frame.md", "sha256": digest, "created": True, "lead_thread_id": meta["lead_thread_id"]}


def cmd_write_generator(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    frame = root / "frame.md"
    if not frame.is_file():
        raise ss.SourceStoreError("frame.md is missing; write the shared frame before any Generator revision")
    require_lead(args, "write Generator revisions")
    lead = require_same_lead(root)
    run = {**resolve_run(args, "Generator"), "lead_thread_id": lead}
    data = read_text_input(args.path)
    with ss.store_lock(root / "generator"):
        versions = generator_versions(root)
        for version in versions:
            checked_generator(root, version)
        version = (versions[-1] if versions else 0) + 1
        ss.atomic_write_bytes(gen_path(root, version), data, exclusive=True, mode=0o444)
        meta = {
            "role": "generator",
            "version": version,
            "sha256": ss.sha256_bytes(data),
            **run,
            "frame_sha256": file_sha(frame),
            "written_at": ss.utc_now(),
        }
        write_json_exclusive(gen_meta_path(root, version), meta)
    return {"version": version, "path": f"generator/v{version}.md", "sha256": meta["sha256"]}


def build_snapshot(root: Path, version: int | None) -> dict[str, Any]:
    body = ss.snapshot(sources_dir(root))
    body.pop("snapshot_sha256")
    versions = generator_versions(root)
    if version is None and versions:
        version = versions[-1]
    if version is not None:
        meta = checked_generator(root, version)
        body["generator_version"] = version
        body["generator_sha256"] = meta["sha256"]
    else:
        body["generator_version"] = None
        body["generator_sha256"] = None
    frame = root / "frame.md"
    body["frame_sha256"] = file_sha(frame) if frame.is_file() else None
    body["snapshot_sha256"] = ss.canonical_sha256(body)
    return body


def cmd_critic_snapshot(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    body = build_snapshot(root, args.version)
    target = snapshot_path(root, body["snapshot_sha256"])
    if not target.exists():
        write_json_exclusive(target, body)
    return body


def load_snapshot(root: Path, digest: str) -> dict[str, Any]:
    if not ss.SHA_RE.match(digest):
        raise ss.SourceStoreError("--snapshot must be a full sha256 from critic-snapshot")
    body = read_json(snapshot_path(root, digest))
    claimed = body.pop("snapshot_sha256", None)
    if claimed != digest or ss.canonical_sha256(body) != digest:
        raise ss.SourceStoreError(f"critic/snapshots/{digest}.json does not match its sha256")
    body["snapshot_sha256"] = digest
    return body


def current_manifest_sha(root: Path) -> str | None:
    raw, _ = ss.read_manifest_bytes(sources_dir(root))
    return ss.sha256_bytes(raw) if raw is not None else None


def launch_reasons(root: Path, gen_meta: dict[str, Any], review_meta: dict[str, Any]) -> list[str]:
    """`reviewed` needs both launches verified as distinct child threads of the bound Lead."""
    reasons: list[str] = []
    try:
        bound = frame_lead(root)
    except ss.SourceStoreError as exc:
        return [str(exc)]
    if bound is None:
        reasons.append("frame.md is not bound to a BB Lead thread, so launches cannot be verified")
    elif lead_thread() != bound:
        reasons.append(f"current Lead thread {lead_thread() or '<none>'} is not the bound Lead {bound}")
    for role, meta in (("Generator", gen_meta), ("Critic", review_meta)):
        run_id = str(meta.get("run_id") or "")
        if meta.get("run_verified") is not True or meta.get("run_source") != "bb-thread":
            reasons.append(f"{role} launch {run_id or '<none>'} is not verified (run_source={meta.get('run_source')})")
            continue
        if meta.get("lead_thread_id") != bound:
            reasons.append(f"{role} launch {run_id} was recorded under another Lead")
        if bound is None:
            continue
        try:
            parent = bb_thread_parent(run_id)
        except ss.SourceStoreError as exc:
            reasons.append(f"{role} launch {run_id}: {exc}")
            continue
        if parent != bound or run_id == bound:
            reasons.append(f"{role} launch {run_id} is not a child thread of the bound Lead {bound}")
    if gen_meta.get("run_id") == review_meta.get("run_id"):
        reasons.append("Critic and Generator share a run id (same context)")
    return reasons


def cmd_write_critic(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    require_lead(args, "write Critic reviews")
    lead = require_same_lead(root)
    version = args.version
    gen_meta = checked_generator(root, version)
    run = {**resolve_run(args, "Critic"), "lead_thread_id": lead}
    run_id = run["run_id"]
    if run_id == gen_meta.get("run_id"):
        raise ss.SourceStoreError(
            "Critic run id equals the Generator run id: the Critic must be an independent launch, "
            "not the same context; the revision stays an unreviewed draft"
        )
    if review_path(root, version).exists():
        raise ss.SourceStoreError(f"critic/v{version}_review.md already exists; reviews are append-only")
    snap = load_snapshot(root, args.snapshot)
    if snap.get("generator_version") != version or snap.get("generator_sha256") != gen_meta["sha256"]:
        raise ss.SourceStoreError(f"snapshot was not taken for generator/v{version}.md")
    if snap.get("frame_sha256") != gen_meta.get("frame_sha256"):
        raise ss.SourceStoreError("snapshot frame.md does not match the frame of the revision")
    problems = ss.verify_store(sources_dir(root))
    if problems:
        raise ss.SourceStoreError("sources/ failed verification: " + "; ".join(problems))
    if snap.get("manifest_sha256") != current_manifest_sha(root):
        raise ss.SourceStoreError("stale snapshot: sources/ changed after critic-snapshot; take a new snapshot")
    data = read_text_input(args.path)
    ss.atomic_write_bytes(review_path(root, version), data, exclusive=True, mode=0o444)
    meta = {
        "role": "critic",
        "version": version,
        "sha256": ss.sha256_bytes(data),
        **run,
        "generator_run_id": gen_meta.get("run_id"),
        "generator_run_source": gen_meta.get("run_source"),
        "frame_sha256": gen_meta.get("frame_sha256"),
        "generator_sha256": gen_meta["sha256"],
        "snapshot_sha256": snap["snapshot_sha256"],
        "manifest_sha256": snap.get("manifest_sha256"),
        "written_at": ss.utc_now(),
    }
    write_json_exclusive(review_meta_path(root, version), meta)
    return {"version": version, "path": f"critic/v{version}_review.md", "sha256": meta["sha256"]}


def review_status(root: Path) -> dict[str, Any]:
    """Decide reviewed vs unreviewed draft; every failed check becomes a reason."""
    reasons: list[str] = []
    versions = generator_versions(root)
    result: dict[str, Any] = {
        "status": UNREVIEWED,
        "latest_version": versions[-1] if versions else None,
        "generator_sha256": None,
        "review_sha256": None,
        "reasons": reasons,
    }
    if not versions:
        reasons.append("no generator revision exists")
        return result
    latest_gen: dict[str, Any] = {}
    for version in versions:
        try:
            meta = checked_generator(root, version)
        except ss.SourceStoreError as exc:
            reasons.append(str(exc))
            continue
        if version == versions[-1]:
            result["generator_sha256"] = meta["sha256"]
            latest_gen = meta
    latest = versions[-1]
    if result["generator_sha256"] is None:
        return result
    if not review_path(root, latest).is_file():
        reasons.append(f"no independent Critic review for generator/v{latest}.md")
        return result
    try:
        meta = read_json(review_meta_path(root, latest))
        if file_sha(review_path(root, latest)) != meta.get("sha256"):
            reasons.append(f"critic/v{latest}_review.md was modified after it was written")
        if meta.get("generator_sha256") != result["generator_sha256"]:
            reasons.append(f"review does not cover the current generator/v{latest}.md")
        if meta.get("generator_run_id") != latest_gen.get("run_id"):
            reasons.append("review metadata does not name the Generator launch of this revision")
        reasons.extend(launch_reasons(root, latest_gen, meta))
        snap = load_snapshot(root, str(meta.get("snapshot_sha256", "")))
        if snap.get("frame_sha256") != latest_gen.get("frame_sha256"):
            reasons.append("the Critic snapshot was taken under a different frame.md")
        problems = ss.verify_store(sources_dir(root))
        reasons.extend(f"sources integrity: {p}" for p in problems)
        if snap.get("manifest_sha256") != current_manifest_sha(root):
            reasons.append("sources/ changed after the Critic snapshot; the review did not see every source")
        result["review_sha256"] = meta.get("sha256")
    except ss.SourceStoreError as exc:
        reasons.append(str(exc))
    if not reasons:
        result["status"] = REVIEWED
    return result


def cmd_finalize(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    require_lead(args, "finalize synthesis.md and the final status")
    require_same_lead(root, strict_frame=False)
    versions = generator_versions(root)
    if not versions:
        raise ss.SourceStoreError("nothing to finalize: no generator revision exists")
    status = review_status(root)
    latest = versions[-1]
    try:
        body = gen_path(root, latest).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ss.SourceStoreError(f"generator/v{latest}.md: cannot read ({type(exc).__name__}); not finalized") from exc
    if status["status"] != REVIEWED:
        reasons = "; ".join(status["reasons"]) or "unknown"
        body = (
            f"{BANNER} — generator revision v{latest} has no valid independent Critic review. "
            f"Reasons: {reasons}\n\n{body}"
        )
    ss.atomic_write_bytes(root / "synthesis.md", body.encode("utf-8"), exclusive=False)
    fact_check = root / "reviews" / f"_fact_check_v{latest}.md"
    if fact_check.is_file():
        try:
            fact_check_bytes = fact_check.read_bytes()
        except OSError as exc:
            raise ss.SourceStoreError(f"{fact_check.name}: cannot read ({type(exc).__name__}); not finalized") from exc
        ss.atomic_write_bytes(root / "reviews" / "_fact_check.md", fact_check_bytes, exclusive=False)
    final = {**status, "finalized_at": ss.utc_now(), "finalized_by": "lead"}
    data = (json.dumps(final, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    ss.atomic_write_bytes(root / "final_status.json", data, exclusive=False)
    return final


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS, help="research output directory")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON output")
    parser = argparse.ArgumentParser(description=DESCRIPTION, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    frame = sub.add_parser("write-frame", parents=[common], help="write the shared frame.md once")
    frame.add_argument("path")
    ingest = sub.add_parser("ingest-source", parents=[common], help="store a source in sources/")
    ingest.add_argument("path", help="file to ingest, or - for stdin")
    ingest.add_argument("--source-id", required=True, help="URL or stable identifier")
    ingest.add_argument("--kind", default="document")
    unavailable = sub.add_parser("record-unavailable", parents=[common], help="record read error/timeout")
    unavailable.add_argument("--source-id", required=True)
    unavailable.add_argument("--reason", required=True)
    unavailable.add_argument("--kind", default="document")
    sub.add_parser("verify-sources", parents=[common], help="re-hash sources/ against the manifest")
    generator = sub.add_parser("write-generator", parents=[common], help="append generator/vN.md")
    generator.add_argument("path")
    generator.add_argument("--role", required=True, help="must be lead")
    generator.add_argument("--run-id", required=True, help="launch id of the Generator")
    generator.add_argument("--run-source", choices=RUN_SOURCES, default=None)
    snap = sub.add_parser("critic-snapshot", parents=[common], help="full sources/ snapshot for the Critic")
    snap.add_argument("--version", type=int, default=None)
    critic = sub.add_parser("write-critic", parents=[common], help="append critic/vN_review.md")
    critic.add_argument("path")
    critic.add_argument("--version", type=int, required=True)
    critic.add_argument("--role", required=True, help="must be lead")
    critic.add_argument("--run-id", required=True, help="launch id of the Critic")
    critic.add_argument("--run-source", choices=RUN_SOURCES, default=None)
    critic.add_argument("--snapshot", required=True, help="snapshot_sha256 from critic-snapshot")
    sub.add_parser("verify-review", parents=[common], help="reviewed or unreviewed draft")
    lint = sub.add_parser("lint-claims", parents=[common], help="check claim-status tags")
    lint.add_argument("path")
    final = sub.add_parser("finalize", parents=[common], help="Lead-only: synthesis.md + final_status.json")
    final.add_argument("--role", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    root_value = getattr(args, "root", None)
    if not root_value:
        print("error: --root is required", file=sys.stderr)
        return 2
    root = Path(root_value)
    try:
        if args.command == "write-frame":
            payload, code = cmd_write_frame(root, args), 0
        elif args.command == "ingest-source":
            payload = ss.ingest_path(sources_dir(root), args.path, args.source_id, kind=args.kind)
            code = 0
        elif args.command == "record-unavailable":
            payload = ss.record_unavailable(sources_dir(root), args.source_id, args.reason, kind=args.kind)
            code = 0
        elif args.command == "verify-sources":
            problems = ss.verify_store(sources_dir(root))
            payload, code = {"ok": not problems, "problems": problems}, (1 if problems else 0)
        elif args.command == "write-generator":
            payload, code = cmd_write_generator(root, args), 0
        elif args.command == "critic-snapshot":
            payload, code = cmd_critic_snapshot(root, args), 0
        elif args.command == "write-critic":
            payload, code = cmd_write_critic(root, args), 0
        elif args.command == "verify-review":
            payload = review_status(root)
            code = 0 if payload["status"] == REVIEWED else 1
        elif args.command == "lint-claims":
            text = ss.read_input(args.path).decode("utf-8", errors="replace")
            payload = ss.lint_claims(text, ss.load_manifest(sources_dir(root)))
            code = 1 if payload["problems"] else 0
        else:
            payload = cmd_finalize(root, args)
            code = 0 if payload["status"] == REVIEWED else 1
    except ss.SourceStoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    ss.emit(payload, as_json)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
