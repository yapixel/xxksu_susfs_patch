"""Production-side dispatch_ledger write-back (P2 closure).

The watcher is read-only; production workflows run this module in a
dedicated job after the production job finishes (success or failure) to
append the outcome to ``dispatch_ledger`` in ``.github/upstream-state.json``
and push that single file to main. This is deliberately *not* part of the
pipeline's atomic delivery: a failed production run never reaches delivery,
and a FULL_STATE_NOOP must not gain metadata activity -- so the ledger
commit is separate, touches only the state file, and is skipped entirely
when there is nothing to record (e.g. a manual dispatch with no uncleared
failures). The production job's own conclusion is unaffected: a red
production run stays red even when the ledger write-back succeeds.

Entry schema (additive; old entries without the new fields stay readable):
    {idempotency_key, source_id, old_commit, new_commit, result,
     run_id, workflow, recorded_at}
    result in success|failure|cleared
A ``cleared`` entry (manual dispatch, D5) carries an empty idempotency_key
and resets the failure count for its source; see checker.dispatch_failure_count.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Mapping, Optional, Sequence

from .checker import dispatch_failure_count, dispatch_ledger

STATE_REL_PATH = Path(".github/upstream-state.json")
KNOWN_SOURCE_IDS = ("backslashxx_kernelsu", "susfs_sultan", "susfs_gki")
# Bounded audit trail: enough to cover the circuit window many times over
# without letting the state file grow without limit.
MAX_LEDGER_ENTRIES = 50

_KEY_RE = re.compile(r"[0-9a-f]{64}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def _validate_record(record: Mapping[str, str]) -> None:
    if record["source_id"] not in KNOWN_SOURCE_IDS:
        raise ValueError(f"unknown source_id {record['source_id']!r}")
    if record.get("idempotency_key") and not _KEY_RE.fullmatch(record["idempotency_key"]):
        raise ValueError(f"idempotency_key for {record['source_id']} must be 64 hex chars")
    for field in ("old_commit", "new_commit"):
        if record.get(field) and not _COMMIT_RE.fullmatch(record[field]):
            raise ValueError(f"{field} for {record['source_id']} must be a 40-char SHA")


def source_has_uncleared_failures(ledger: Sequence[Mapping], source_id: str) -> bool:
    keys = {str(e["idempotency_key"]) for e in ledger
            if e.get("source_id") == source_id and e.get("idempotency_key")}
    return any(dispatch_failure_count(ledger, key) > 0 for key in keys)


def plan_ledger_entries(
    state: Mapping,
    records: Sequence[Mapping[str, str]],
    result: str,
    *,
    clear_requested: bool = False,
    run_id: str = "",
    workflow: str = "",
    recorded_at: Optional[str] = None,
) -> list[dict]:
    """Entries to append for one finished production run.

    ``records`` is one entry per source the workflow covers, with
    idempotency_key / new_commit empty when not supplied. A source with a
    key gets a success/failure outcome entry. Circuit clearing (D5: manual
    dispatch clears) applies to a source when explicitly requested, or when
    the source was dispatched without a key -- identified by an explicit
    new_commit override, or by a wholly keyless/override-less dispatch
    (manual re-run). A watcher dispatch for one Patch 51 source therefore
    never clears the other source. A ``cleared`` entry is only planned when
    the source actually has uncleared failures, so a routine manual
    FULL_STATE_NOOP writes nothing.
    """
    if result not in ("success", "failure"):
        raise ValueError(f"result must be success|failure, got {result!r}")
    for record in records:
        _validate_record(record)
    recorded_at = recorded_at or datetime.datetime.now(
        datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger = dispatch_ledger(state)
    any_key = any(r.get("idempotency_key") for r in records)
    any_override = any(r.get("new_commit") for r in records)
    entries: list[dict] = []
    for record in records:
        base = {
            "source_id": record["source_id"],
            "old_commit": record.get("old_commit", ""),
            "new_commit": record.get("new_commit") or record.get("old_commit", ""),
            "run_id": run_id,
            "workflow": workflow,
            "recorded_at": recorded_at,
        }
        if record.get("idempotency_key"):
            entries.append({**base, "idempotency_key": record["idempotency_key"],
                            "result": result})
        in_clear_scope = clear_requested or (
            not record.get("idempotency_key")
            and (bool(record.get("new_commit")) or (not any_key and not any_override)))
        if in_clear_scope and source_has_uncleared_failures(ledger, record["source_id"]):
            entries.append({**base, "idempotency_key": "", "result": "cleared"})
    return entries


def append_entries(state: Mapping, entries: Sequence[Mapping]) -> tuple[dict, bool]:
    """Return (new_state, changed); dedupes by (run_id, key, source, result)
    so a retried ledger job does not double-record, and prunes to the most
    recent MAX_LEDGER_ENTRIES."""
    data = copy.deepcopy(dict(state))
    ledger = [dict(e) for e in dispatch_ledger(data)]
    seen = {(str(e.get("run_id", "")), str(e.get("idempotency_key", "")),
             str(e.get("source_id", "")), str(e.get("result", "")))
            for e in ledger if e.get("run_id")}
    changed = False
    for entry in entries:
        marker = (str(entry.get("run_id", "")), str(entry.get("idempotency_key", "")),
                  str(entry.get("source_id", "")), str(entry.get("result", "")))
        if entry.get("run_id") and marker in seen:
            continue
        seen.add(marker)
        ledger.append(dict(entry))
        changed = True
    ledger = ledger[-MAX_LEDGER_ENTRIES:]
    if ledger != [dict(e) for e in dispatch_ledger(data)]:
        changed = True
    if changed:
        data["dispatch_ledger"] = ledger
    return data, changed


def _git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo_root,
                          capture_output=True, text=True, check=check)


def _old_commits(repo_root: Path, base_sha: str, state: Mapping) -> dict[str, str]:
    """Accepted commits before this run: from the dispatch SHA's state when
    available (post-delivery main already carries the new commit)."""
    source = state
    if base_sha:
        proc = _git(repo_root, "show", f"{base_sha}:{STATE_REL_PATH.as_posix()}",
                    check=False)
        if proc.returncode == 0:
            try:
                source = json.loads(proc.stdout)
            except json.JSONDecodeError:
                pass
    authoritative = source.get("sources", {}).get("authoritative", {})
    return {sid: str(info.get("commit", ""))
            for sid, info in authoritative.items() if isinstance(info, Mapping)}


def _write_state(repo_root: Path, data: Mapping) -> None:
    # sort_keys matches the shipped state file's key order.
    (repo_root / STATE_REL_PATH).write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def record_and_maybe_push(repo_root: Path, records, result: str, *,
                          clear_requested: bool, run_id: str, workflow: str,
                          base_sha: str, push: bool, attempts: int = 3) -> list[dict]:
    """Append planned entries; with push, commit only the state file on top
    of origin/main and push, retrying on a moved main. Returns the entries
    actually appended (empty when there was nothing to record)."""
    if push:
        dirty = _git(repo_root, "status", "--porcelain").stdout.strip()
        if dirty:
            raise RuntimeError(f"refusing ledger push from dirty tree:\n{dirty}")
    for attempt in range(attempts):
        if push:
            _git(repo_root, "fetch", "origin", "main")
            _git(repo_root, "reset", "--hard", "origin/main")
        state = json.loads((repo_root / STATE_REL_PATH).read_text(encoding="utf-8"))
        old = _old_commits(repo_root, base_sha, state)
        filled = [{**r, "old_commit": r.get("old_commit") or old.get(r["source_id"], "")}
                  for r in records]
        entries = plan_ledger_entries(state, filled, result,
                                      clear_requested=clear_requested,
                                      run_id=run_id, workflow=workflow)
        data, changed = append_entries(state, entries)
        if not changed:
            return []
        _write_state(repo_root, data)
        if not push:
            return entries
        _git(repo_root, "add", "--", STATE_REL_PATH.as_posix())
        if not _git(repo_root, "config", "user.name", check=False).stdout.strip():
            _git(repo_root, "config", "user.name", "github-actions[bot]")
            _git(repo_root, "config", "user.email",
                 "41898282+github-actions[bot]@users.noreply.github.com")
        summary = ", ".join(f"{e['source_id']}={e['result']}" for e in entries)
        _git(repo_root, "commit", "-m",
             f"auto(ledger): record dispatch outcome ({summary}) [skip ci]\n\n"
             f"Run: {workflow} #{run_id}\n")
        proc = _git(repo_root, "push", "origin", "HEAD:main", check=False)
        if proc.returncode == 0:
            return entries
        if attempt == attempts - 1:
            raise RuntimeError(f"ledger push failed:\n{proc.stderr}")
    return []  # pragma: no cover - loop always returns or raises


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Record production dispatch outcome in dispatch_ledger")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--result", required=True, choices=("success", "failure"))
    parser.add_argument("--record", action="append", default=[],
                        help="source_id:idempotency_key:new_commit (key/new may be empty)")
    parser.add_argument("--clear-circuit-breaker", action="store_true",
                        help="Explicitly clear the circuit for the recorded sources (D5)")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--workflow", default="")
    parser.add_argument("--base-sha", default="",
                        help="Dispatch SHA whose state holds the pre-run accepted commits")
    parser.add_argument("--push", action="store_true",
                        help="Commit the state file on origin/main and push (ledger job)")
    args = parser.parse_args(argv)
    records = []
    for item in args.record:
        parts = item.split(":")
        if len(parts) != 3:
            parser.error(f"--record must be source_id:key:new_commit, got {item!r}")
        records.append({"source_id": parts[0], "idempotency_key": parts[1],
                        "new_commit": parts[2]})
    if not records:
        parser.error("at least one --record is required")
    try:
        entries = record_and_maybe_push(
            args.repo_root.resolve(), records, args.result,
            clear_requested=args.clear_circuit_breaker, run_id=args.run_id,
            workflow=args.workflow, base_sha=args.base_sha, push=args.push)
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ledger write-back FAILED: {exc}", file=sys.stderr)
        return 1
    if not entries:
        print("dispatch_ledger: nothing to record (no key, no uncleared failures)")
    for entry in entries:
        print(f"dispatch_ledger: {entry['source_id']} {entry['result']} "
              f"key={entry['idempotency_key'] or '-'} "
              f"{entry['old_commit'][:12]}..{entry['new_commit'][:12]} "
              f"run={entry['run_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
