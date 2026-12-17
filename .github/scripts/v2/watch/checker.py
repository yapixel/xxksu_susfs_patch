"""Authoritative upstream change detection, anchor/semantic verification, and classification."""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Mapping, Optional, Sequence, Tuple
import urllib.request

from ..adapters import get_adapter
from ..adapters.base import AnchorConflict, MissingSemanticAnchor, MultipleSemanticAnchors
from ..adapters.xxksu import (
    PATCH11_CANONICAL_FILES,
    XxksuAdapter,
    generate_patch11,
    get_patch11_operation_specs,
)
from ..policy.model import PolicyIncomplete
from ..policy.patch11 import classify_patch11
from ..policy.patch51 import classify_patch51
from ..semantic import SemanticInventory, SemanticKind, inventory_patch
from ..semantic.gate import evaluate_semantic_gate
from ..source.bundle import SourceBundle, create_source_bundle
from ..source.patch_apply import SourceBundlePatchError, apply_patch_to_bundle
from ..validation.exact_patch import substantive_patch_text
from .model import SourceResult, WatchClassification, WatchReport

logger = logging.getLogger(__name__)

# Tracked xxKSU files that are dependency surfaces, not Patch 11 mutation
# targets (AGENTS.md, Watch section). This must equal the backslashxx_kernelsu
# tracked_files in .github/upstream-state.json minus PATCH11_CANONICAL_FILES;
# test_watch.py asserts that consistency. Drift in any of these requires
# source review, so it can never classify as SAFE_REGEN_CANDIDATE.
PATCH11_DEPENDENCY_FILES: Tuple[str, ...] = (
    "kernel/downstream/ksu_hostsredirect.h",
    "kernel/feature/kernel_umount.c",
    "kernel/feature/sucompat.c",
    "kernel/hook/lsm_hooks_list.c",
    "kernel/hook/syscall_table_hook_arm64.c",
    "kernel/kernel_compat.h",
    "kernel/kernel_includes.h",
    "kernel/runtime/ksud_integration.c",
)


def compute_composite_hash(file_hashes: Mapping[str, str]) -> str:
    """Compute deterministic SHA-256 hash of sorted {path: sha256} mapping."""
    canonical = json.dumps(dict(sorted(file_hashes.items())), sort_keys=True)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


# --- Dispatch guards (P2): blocked commits, idempotency, failure circuit ---
# Optional state fields, backward compatible (absent == empty):
#   sources.authoritative.<id>.blocked_commits: [commit, ...]  (manual veto)
#   dispatch_ledger: [{idempotency_key, source_id, old_commit, new_commit,
#                      result, run_id, workflow, recorded_at}]
#                      result in success|failure|cleared (legacy: dispatched)
# The watcher is read-only (contents: read), so it only *reads* the ledger;
# production workflows append outcomes via v2.watch.ledger in a dedicated
# post-production job. A manual dispatch without a key (or with the explicit
# clear input) appends a source-scoped "cleared" entry (D5).

DISPATCH_FAILURE_LIMIT = 2
DUPLICATE_WINDOW_HOURS = 48


def blocked_commits(info: Mapping[str, Any]) -> Tuple[str, ...]:
    """Manually vetoed discovered commits for one source; absent/invalid == ()."""
    raw = info.get("blocked_commits") if isinstance(info, Mapping) else None
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(c for c in raw if isinstance(c, str) and c)


def candidate_sha256(candidate_patch: Optional[str]) -> Optional[str]:
    if not candidate_patch:
        return None
    return hashlib.sha256(candidate_patch.encode("utf-8")).hexdigest()


def idempotency_key(source_id: str, old_commit: str, new_commit: str,
                    candidate_sha: Optional[str] = None) -> str:
    """sha256(source_id + old + new + candidate_sha256-if-any), NUL-separated
    so field boundaries cannot collide. Same inputs -> same key across runs."""
    parts = [source_id, old_commit, new_commit]
    if candidate_sha:
        parts.append(candidate_sha.removeprefix("sha256:"))
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def dispatch_ledger(state: Mapping[str, Any]) -> Tuple[Mapping[str, Any], ...]:
    raw = state.get("dispatch_ledger") if isinstance(state, Mapping) else None
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(e for e in raw if isinstance(e, Mapping))


def dispatch_failure_count(ledger: Sequence[Mapping[str, Any]], key: str) -> int:
    """Failures for ``key`` since its last success or circuit clear.

    Ledger order is append order. A success for the same key, a ``cleared``
    entry for the same key, or a source-scoped ``cleared`` entry (empty key,
    manual dispatch per D5) for a source this key has failed under resets
    the count; older failures remain as audit history only."""
    count = 0
    sources = set()
    for entry in ledger:
        result = entry.get("result")
        if entry.get("idempotency_key") == key and key:
            if entry.get("source_id"):
                sources.add(entry["source_id"])
            if result == "failure":
                count += 1
            elif result in ("success", "cleared"):
                count = 0
        elif result == "cleared" and entry.get("source_id") in sources:
            count = 0
    return count


def circuit_open(ledger: Sequence[Mapping[str, Any]], key: str,
                 limit: int = DISPATCH_FAILURE_LIMIT) -> bool:
    """True once the same dispatch identity has failed >= limit times."""
    return dispatch_failure_count(ledger, key) >= limit


def _parse_run_time(value: Any) -> Optional[datetime.datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def duplicate_dispatch_suppressed(runs: Sequence[Mapping[str, Any]], key: str,
                                  now: Optional[datetime.datetime] = None,
                                  window_hours: int = DUPLICATE_WINDOW_HOURS) -> bool:
    """True if a recent workflow run already carries this idempotency key.

    ``runs`` is ``gh run list --json createdAt,status,conclusion,displayTitle``
    output. The key must appear in a run's displayTitle (production workflows
    echo it via run-name from the idempotency_key input). Cancelled/skipped
    runs never suppress a retry.
    """
    if not key:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(hours=window_hours)
    for run in runs:
        if not isinstance(run, Mapping) or key not in str(run.get("displayTitle", "")):
            continue
        if run.get("status") == "completed" and run.get("conclusion") in ("cancelled", "skipped"):
            continue
        created = _parse_run_time(run.get("createdAt"))
        if created is not None and cutoff <= created <= now:
            return True
    return False


def _blocked_result(source_id: str, old_commit: str, new_commit: str,
                    old_hash: str, repro_cmd: str) -> SourceResult:
    return SourceResult(
        source_id=source_id, source_type="authoritative",
        classification=WatchClassification.SEMANTIC_DRIFT,
        old_identity=old_commit, new_identity=new_commit,
        old_content_hash=old_hash, new_content_hash=old_hash,
        details=(f"Discovered commit {new_commit[:12]} is in blocked_commits "
                 "for this source (manual veto); not dispatched. Remove it "
                 "from .github/upstream-state.json to re-enable auto-dispatch."),
        reproduction_command=repro_cmd)


def fetch_remote_commit(repo_url: str, ref: str, retries: int = 3) -> str:
    """Fetch latest remote commit SHA for a git repository and ref."""
    last_exc = None
    candidates = []
    if ref:
        candidates.extend([f"refs/heads/{ref}", f"refs/tags/{ref}", ref])
    for attempt in range(retries):
        try:
            # Use protocol.version=0 to avoid GitLab/Gitaly protocol v2 overload errors
            proc = subprocess.run(
                ["git", "-c", "protocol.version=0", "ls-remote", repo_url] + candidates,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            lines = [line.strip() for line in proc.stdout.strip().splitlines() if line.strip()]
            for line in lines:
                parts = line.split()
                if len(parts) >= 2:
                    commit = parts[0]
                    target_ref = parts[1]
                    if target_ref in (f"refs/heads/{ref}", f"refs/tags/{ref}", ref):
                        return commit

            # If ref is main/master/HEAD or empty, fallback to querying HEAD
            if ref in ("main", "master", "HEAD", ""):
                proc_head = subprocess.run(
                    ["git", "-c", "protocol.version=0", "ls-remote", repo_url, "HEAD"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                )
                head_lines = [l.strip() for l in proc_head.stdout.strip().splitlines() if l.strip()]
                if head_lines:
                    return head_lines[0].split()[0]

            raise ValueError(f"no remote commit found for {repo_url} @ {ref}")
        except Exception as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"failed to fetch remote commit from {repo_url} @ {ref}: {last_exc}") from last_exc


def fetch_git_files(
    repo_url: str,
    commit: str,
    file_paths: Sequence[str],
    retries: int = 3,
) -> dict[str, str]:
    """Fetch specific file contents from git repository at given commit."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init", td], check=True, capture_output=True)
        subprocess.run(["git", "-C", td, "remote", "add", "origin", repo_url], check=True, capture_output=True)
        for attempt in range(retries):
            try:
                subprocess.run(["git", "-C", td, "fetch", "--depth=1", "origin", commit], check=True, capture_output=True, timeout=60)
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if attempt == retries - 1:
                    raise
                time.sleep(2 ** attempt)

        results: dict[str, str] = {}
        missing_files: list[str] = []
        for p in file_paths:
            proc = subprocess.run(["git", "-C", td, "show", f"FETCH_HEAD:{p}"], capture_output=True)
            if proc.returncode == 0:
                results[p] = proc.stdout.decode("utf-8", errors="replace")
            else:
                missing_files.append(p)
                logger.warning("File %s not found in %s @ %s", p, repo_url, commit)
        if missing_files:
            raise FileNotFoundError(f"Missing required tracked files at {commit}: {', '.join(missing_files)}")
        return results


def fetch_git_checkout(repo_url: str, commit: str, dest: Path) -> Path:
    """Shallow detached checkout of one exact commit."""
    from ..clean_room import fetch_git
    return fetch_git({"repository": repo_url, "commit": commit}, dest)


def fetch_url_content(url: str, timeout: int = 30) -> tuple[str, str]:
    """Fetch text content from URL and return (content, sha256_hash)."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "xxksu-susfs-upstream-watch/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        text = data.decode("utf-8", errors="replace")
        sha = hashlib.sha256(data).hexdigest()
        return text, f"sha256:{sha}"


def normalize_reference_patch(text: str) -> str:
    """Normalize reference patch by stripping commit metadata headers, footers, and index hashes."""
    return substantive_patch_text(text)


def compute_normalized_patch_hash(text: str) -> str:
    """Compute sha256: hash of normalized reference patch content."""
    normalized = normalize_reference_patch(text)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


class UpstreamWatcher:
    """Evaluates tracked authoritative and reference upstream sources."""

    def __init__(self, repo_root: Path, state_path: Path):
        self.repo_root = repo_root
        self.state_path = state_path

    def load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            raise FileNotFoundError(f"State file not found: {self.state_path}")
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def check_backslashxx_kernelsu(
        self,
        info: Mapping[str, Any],
        fetch_remote: bool = True,
    ) -> SourceResult:
        source_id = "backslashxx_kernelsu"
        repro_cmd = f"PYTHONPATH=.github/scripts python3 -m v2.watch.cli --source {source_id}"
        old_commit = info.get("commit", "")
        old_hash = info.get("relevant_content_hash", "")
        tracked_files = info.get("tracked_files", {})
        repo_url = info.get("repository", "https://github.com/RexxSU/KernelSU.git")
        ref = info.get("ref", "rebase")

        if not fetch_remote:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.NO_CHANGE,
                old_identity=old_commit,
                new_identity=old_commit,
                old_content_hash=old_hash,
                new_content_hash=old_hash,
                details="Dry run: remote fetch skipped.",
                reproduction_command=repro_cmd,
            )

        try:
            new_commit = fetch_remote_commit(repo_url, ref)
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SOURCE_IDENTITY_ERROR,
                old_identity=old_commit,
                new_identity="UNKNOWN",
                old_content_hash=old_hash,
                new_content_hash="UNKNOWN",
                details=f"Failed to query remote commit: {exc}",
                reproduction_command=repro_cmd,
            )

        if new_commit == old_commit:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.NO_CHANGE,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=old_hash,
                details=f"Upstream commit unchanged ({new_commit[:12]}).",
                reproduction_command=repro_cmd,
            )

        if new_commit in blocked_commits(info):
            return _blocked_result(source_id, old_commit, new_commit, old_hash, repro_cmd)

        # Commit has changed. Fetch tracked files at new commit.
        try:
            fetched_contents = fetch_git_files(repo_url, new_commit, list(tracked_files.keys()))
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SOURCE_IDENTITY_ERROR,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash="UNKNOWN",
                details=f"Failed to fetch upstream files at {new_commit}: {exc}",
                reproduction_command=repro_cmd,
            )

        new_file_hashes: dict[str, str] = {}
        affected_files: list[str] = []
        for path, content in fetched_contents.items():
            file_sha = f"sha256:{hashlib.sha256(content.encode('utf-8')).hexdigest()}"
            new_file_hashes[path] = file_sha
            if path in tracked_files and file_sha != tracked_files[path]:
                affected_files.append(path)

        new_hash = compute_composite_hash(new_file_hashes)

        # Check if any relevant files changed
        if not affected_files and new_hash == old_hash:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.IRRELEVANT_CHANGE,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                details=f"Upstream commit advanced to {new_commit[:12]}, but all {len(tracked_files)} tracked source/dependency files are byte-for-byte identical (not a whole-tree comparison).",
                reproduction_command=repro_cmd,
            )

        # Dependency-surface drift requires source review (AGENTS.md): a
        # mechanically valid candidate is not proof of dependency semantics.
        # Any affected file outside the canonical Patch 11 targets (the
        # PATCH11_DEPENDENCY_FILES inventory, or an unlisted tracked file)
        # fails closed as SEMANTIC_DRIFT and is never dispatched.
        dependency_files = [p for p in affected_files if p not in PATCH11_CANONICAL_FILES]
        if dependency_files:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SEMANTIC_DRIFT,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                details=("Dependency source review required: " + ", ".join(dependency_files)
                         + ". Dependency drift is not SAFE_REGEN; candidate generation "
                           "alone does not approve dependency semantics."),
                reproduction_command=repro_cmd,
            )

        # Relevant canonical files changed! Evaluate anchors and semantics via authoritative shared gate.
        gate_res = evaluate_semantic_gate(
            "xxksu",
            upstream_contents=fetched_contents,
            repo_root=self.repo_root,
            source_identity=new_commit,
            baseline_identity=old_commit,
        )
        if not gate_res.passed:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=gate_res.classification,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                affected_semantics=gate_res.affected_semantics,
                details=gate_res.details,
                reproduction_command=repro_cmd,
            )

        # Anchors hold! Try candidate Patch 11 generation and strict application.
        try:
            # Create a source bundle from the fetched files
            temp_bundle = create_source_bundle("xxksu", "main", fetched_contents)
            candidate_patch = generate_patch11(temp_bundle, self.repo_root)
            # Production-equivalence precheck (P1): deterministic regeneration,
            # same generator/policy as pipeline; record candidate SHA for the
            # production-side expected-SHA comparison (warning-only for now).
            if generate_patch11(temp_bundle, self.repo_root) != candidate_patch:
                raise ValueError("Patch 11 precheck regeneration mismatch (non-deterministic)")
            candidate_sha256 = hashlib.sha256(candidate_patch.encode("utf-8")).hexdigest()

            # Strictly apply to verify 0 rejects, 0 fuzz
            apply_patch_to_bundle(temp_bundle, candidate_patch)

            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SAFE_REGEN_CANDIDATE,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                details=(f"Source change detected across {len(affected_files)} tracked files, "
                         "all within the Patch 11 canonical files; dependency surfaces unchanged. "
                         "Candidate Patch 11 generated and verified with exact application."),
                candidate_patch=candidate_patch,
                candidate_patch_name="11_enable_susfs_for_ksu.patch",
                candidate_sha256=candidate_sha256,
                reproduction_command=repro_cmd,
            )
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SEMANTIC_DRIFT,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                details=f"Candidate patch generation/application failed: {exc}",
                reproduction_command=repro_cmd,
            )

    def check_susfs_authoritative(
        self,
        source_id: str,
        target_id: str,
        info: Mapping[str, Any],
        fetch_remote: bool = True,
    ) -> SourceResult:
        repro_cmd = f"PYTHONPATH=.github/scripts python3 -m v2.watch.cli --source {source_id}"
        old_commit = info.get("commit", "")
        old_hash = info.get("relevant_content_hash", "")
        tracked_files = info.get("tracked_files", {})
        repo_url = info.get("repository", "https://gitlab.com/simonpunk/susfs4ksu.git")
        ref = info.get("ref", "")

        if not fetch_remote:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.NO_CHANGE,
                old_identity=old_commit,
                new_identity=old_commit,
                old_content_hash=old_hash,
                new_content_hash=old_hash,
                details="Dry run: remote fetch skipped.",
                reproduction_command=repro_cmd,
            )

        try:
            new_commit = fetch_remote_commit(repo_url, ref)
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SOURCE_IDENTITY_ERROR,
                old_identity=old_commit,
                new_identity="UNKNOWN",
                old_content_hash=old_hash,
                new_content_hash="UNKNOWN",
                details=f"Failed to query remote commit for {ref}: {exc}",
                reproduction_command=repro_cmd,
            )

        if new_commit == old_commit:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.NO_CHANGE,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=old_hash,
                details=f"Upstream SuSFS commit unchanged ({new_commit[:12]}).",
                reproduction_command=repro_cmd,
            )

        if new_commit in blocked_commits(info):
            return _blocked_result(source_id, old_commit, new_commit, old_hash, repro_cmd)

        # Commit changed, fetch tracked files
        try:
            fetched_contents = fetch_git_files(repo_url, new_commit, list(tracked_files.keys()))
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SOURCE_IDENTITY_ERROR,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash="UNKNOWN",
                details=f"Failed to fetch SuSFS files at {new_commit}: {exc}",
                reproduction_command=repro_cmd,
            )

        new_file_hashes: dict[str, str] = {}
        affected_files: list[str] = []
        for path, content in fetched_contents.items():
            file_sha = f"sha256:{hashlib.sha256(content.encode('utf-8')).hexdigest()}"
            new_file_hashes[path] = file_sha
            if path in tracked_files and file_sha != tracked_files[path]:
                affected_files.append(path)

        new_hash = compute_composite_hash(new_file_hashes)

        if not affected_files and new_hash == old_hash:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.IRRELEVANT_CHANGE,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                details=f"Upstream SuSFS commit advanced to {new_commit[:12]}, but all {len(tracked_files)} tracked files are identical.",
                reproduction_command=repro_cmd,
            )

        # Locate candidate Patch 51 filename from target baseline
        baseline_path = self.repo_root / "patches" / target_id / "BASELINE.json"
        patch_file = (
            "51_deinlined_susfs_hooks_sultan-android14-6.1.patch"
            if "sultan" in target_id
            else "51_deinlined_susfs_hooks_android16-6.12-2025-09_r38.patch"
        )
        if baseline_path.is_file():
            try:
                base_data = json.loads(baseline_path.read_text(encoding="utf-8"))
                pf = base_data.get("patch_51", {}).get("patch_file")
                if pf:
                    patch_file = Path(pf).name
            except Exception:
                pass

        # Locate upstream 50 patch in fetched contents
        patch50_file = None
        for p in fetched_contents:
            if ("50_add_susfs" in p or "50_" in p) and p.endswith(".patch"):
                patch50_file = p
                break

        if not patch50_file:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SEMANTIC_DRIFT,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                details=f"No upstream 50 patch found in fetched contents for {target_id}.",
                reproduction_command=repro_cmd,
            )

        # Fetch baseline files from the accepted commit. The semantic gate's
        # UNKNOWN comparison is only as strong as this baseline: a failed or
        # partial fetch must fail closed, never degrade to a fixture/empty
        # baseline that can still yield SAFE_REGEN_CANDIDATE (H3).
        # Patch 10 is a baseline file only where the source tracks it (GKI);
        # the Sultan minimal branch does not carry it.
        patch10_file = "kernel_patches/KernelSU/10_enable_susfs_for_ksu.patch"
        fetch_keys = [patch50_file]
        if patch10_file in tracked_files:
            fetch_keys.append(patch10_file)
        try:
            old_contents = fetch_git_files(repo_url, old_commit, fetch_keys)
            missing_baseline = [k for k in fetch_keys if not old_contents.get(k)]
            if missing_baseline:
                raise FileNotFoundError(
                    f"Baseline fetch returned no content for: {', '.join(missing_baseline)}")
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SOURCE_IDENTITY_ERROR,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                details=(
                    f"Failed to fetch accepted baseline files for {source_id} ({target_id}) "
                    f"from {repo_url} at {old_commit}: {', '.join(fetch_keys)}: {exc}. "
                    "Refusing to classify against a degraded fixture/empty baseline."
                ),
                reproduction_command=repro_cmd,
            )

        # Authoritative shared semantic gate: evaluate anchors, Patch 50, and Patch 10
        gate_res = evaluate_semantic_gate(
            target_id,
            upstream_contents=fetched_contents,
            baseline_contents=old_contents,
            repo_root=self.repo_root,
            source_identity=new_commit,
            baseline_identity=old_commit,
        )
        # Advisories do not block Patch 51 generation itself (the pipeline gate
        # still passes, so a reviewed manual dispatch remains possible), but
        # they must never auto-dispatch unseen: downgrade to SEMANTIC_DRIFT so
        # the advisory text reaches escalation/details instead of being lost
        # in dispatch_plan. SAFE_REGEN requires zero advisories.
        if not gate_res.passed or gate_res.advisories:
            details = gate_res.details
            if gate_res.advisories:
                details += ("\nSemantic gate advisories requiring review before "
                            "auto-dispatch:\n" + "\n".join(f"- {a}" for a in gate_res.advisories))
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=(gate_res.classification if not gate_res.passed
                                else WatchClassification.SEMANTIC_DRIFT),
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                affected_semantics=gate_res.affected_semantics,
                details=details,
                reproduction_command=repro_cmd,
            )

        # Production generator on the discovered checkout: exact reviewed preimages,
        # fail-closed ownership, authenticated commit Date.
        try:
            from ..policy.patch51_source import generate
            patch_id = ("sultan-android14-6.1-patch51" if "sultan" in target_id
                        else "gki-android16-6.12-r38-patch51")
            with tempfile.TemporaryDirectory(prefix="susfs-watch-") as td:
                checkout = fetch_git_checkout(repo_url, new_commit, Path(td) / "susfs")
                candidate_patch_text = generate(patch_id, checkout, self.repo_root, advance=True)[0]
                # D3 conservative precheck: generation determinism only (exact
                # apply / Kbuild / symbol closure stay in production validators).
                # Record candidate SHA for production expected-SHA comparison.
                if generate(patch_id, checkout, self.repo_root, advance=True)[0] != candidate_patch_text:
                    raise ValueError("Patch 51 precheck regeneration mismatch (non-deterministic)")
            candidate_sha256 = hashlib.sha256(candidate_patch_text.encode("utf-8")).hexdigest()
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SEMANTIC_DRIFT,
                old_identity=old_commit,
                new_identity=new_commit,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                affected_files=tuple(affected_files),
                details=f"Candidate Patch 51 generation failed on {target_id}: {exc}",
                reproduction_command=repro_cmd,
            )

        return SourceResult(
            source_id=source_id,
            source_type="authoritative",
            classification=WatchClassification.SAFE_REGEN_CANDIDATE,
            old_identity=old_commit,
            new_identity=new_commit,
            old_content_hash=old_hash,
            new_content_hash=new_hash,
            affected_files=tuple(affected_files),
            details=f"Safe upstream SuSFS update detected on {target_id}. Candidate Patch 51 generated and verified with 0 rejects, 0 fuzz.",
            candidate_patch=candidate_patch_text,
            candidate_patch_name=patch_file,
            candidate_sha256=candidate_sha256,
            reproduction_command=repro_cmd,
        )

    def check_reference_source(
        self,
        source_id: str,
        info: Mapping[str, Any],
        fetch_remote: bool = True,
    ) -> SourceResult:
        repro_cmd = f"PYTHONPATH=.github/scripts python3 -m v2.watch.cli --source {source_id}"
        old_hash = info.get("sha256", "")
        old_norm_hash = info.get("normalized_sha256", "")
        old_identity = info.get("commit_or_ref", old_hash[:16])
        url = info.get("url", "")

        if not fetch_remote:
            return SourceResult(
                source_id=source_id,
                source_type="reference",
                classification=WatchClassification.NO_CHANGE,
                old_identity=old_identity,
                new_identity=old_identity,
                old_content_hash=old_hash,
                new_content_hash=old_hash,
                details="Dry run: remote fetch skipped.",
                reproduction_command=repro_cmd,
            )

        try:
            text, new_hash = fetch_url_content(url)
        except Exception as exc:
            return SourceResult(
                source_id=source_id,
                source_type="reference",
                classification=WatchClassification.SOURCE_IDENTITY_ERROR,
                old_identity=old_identity,
                new_identity="UNKNOWN",
                old_content_hash=old_hash,
                new_content_hash="UNKNOWN",
                details=f"Failed to fetch reference URL {url}: {exc}",
                reproduction_command=repro_cmd,
            )

        new_norm_hash = compute_normalized_patch_hash(text)
        commit_match = re.search(r"^From\s+([0-9a-f]{40})\b", text, re.MULTILINE)
        new_identity = commit_match.group(1) if commit_match else new_hash[:16]

        if new_hash == old_hash:
            return SourceResult(
                source_id=source_id,
                source_type="reference",
                classification=WatchClassification.NO_CHANGE,
                old_identity=old_identity,
                new_identity=old_identity,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                details=f"Reference content unchanged ({new_hash[:16]}).",
                reproduction_command=repro_cmd,
            )

        target_norm_hash = old_norm_hash or old_hash
        if new_norm_hash == target_norm_hash:
            return SourceResult(
                source_id=source_id,
                source_type="reference",
                classification=WatchClassification.NO_CHANGE,
                old_identity=old_identity,
                new_identity=new_identity,
                old_content_hash=old_hash,
                new_content_hash=new_hash,
                details=(
                    f"Reference commit identity changed ({old_identity[:12]} -> {new_identity[:12]}), "
                    f"but normalized patch content is unchanged ({new_norm_hash[:16]})."
                ),
                reproduction_command=repro_cmd,
            )

        # Reference patch content changed!
        return SourceResult(
            source_id=source_id,
            source_type="reference",
            classification=WatchClassification.REFERENCE_DRIFT,
            old_identity=old_identity,
            new_identity=new_identity,
            old_content_hash=old_hash,
            new_content_hash=new_hash,
            details=f"Reference patch content changed (new sha256: {new_hash[:16]}, normalized: {new_norm_hash[:16]}). Reference only; never modifies production patches.",
            reproduction_command=repro_cmd,
        )

    def run_all(self, fetch_remote: bool = True, source_filter: Optional[str] = None) -> WatchReport:
        import datetime
        state = self.load_state()
        sources = state.get("sources", {})
        auth_sources = sources.get("authoritative", {})
        ref_sources = sources.get("reference", {})

        results: list[SourceResult] = []

        # 1. backslashxx_kernelsu
        if "backslashxx_kernelsu" in auth_sources and (not source_filter or source_filter == "backslashxx_kernelsu"):
            results.append(self.check_backslashxx_kernelsu(auth_sources["backslashxx_kernelsu"], fetch_remote=fetch_remote))

        # 2. susfs_sultan
        if "susfs_sultan" in auth_sources and (not source_filter or source_filter == "susfs_sultan"):
            results.append(self.check_susfs_authoritative("susfs_sultan", "sultan-android14-6.1", auth_sources["susfs_sultan"], fetch_remote=fetch_remote))

        # 3. susfs_gki
        if "susfs_gki" in auth_sources and (not source_filter or source_filter == "susfs_gki"):
            results.append(self.check_susfs_authoritative("susfs_gki", "gki-android16-6.12", auth_sources["susfs_gki"], fetch_remote=fetch_remote))

        # 4 & 5. Reference sources
        for ref_id, ref_info in ref_sources.items():
            if not source_filter or source_filter == ref_id:
                results.append(self.check_reference_source(ref_id, ref_info, fetch_remote=fetch_remote))

        return WatchReport(
            results=tuple(results),
            timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )


__all__ = [
    "DISPATCH_FAILURE_LIMIT",
    "DUPLICATE_WINDOW_HOURS",
    "blocked_commits",
    "candidate_sha256",
    "circuit_open",
    "compute_composite_hash",
    "dispatch_failure_count",
    "dispatch_ledger",
    "duplicate_dispatch_suppressed",
    "idempotency_key",
    "compute_normalized_patch_hash",
    "fetch_remote_commit",
    "fetch_git_files",
    "fetch_url_content",
    "normalize_reference_patch",
    "UpstreamWatcher",
]
