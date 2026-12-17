"""CLI driver for upstream watch, candidate generation, and issue escalation."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Callable, Mapping, Optional, Tuple

from .checker import (
    UpstreamWatcher,
    candidate_sha256,
    circuit_open,
    dispatch_failure_count,
    dispatch_ledger,
    idempotency_key,
)
from .escalation import close_resolved_issues, escalate_issue
from .dashboard import render_source_identity
from .model import SourceResult, WatchClassification, WatchReport

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# The three authoritative sources a full watcher run must always evaluate.
AUTHORITATIVE_SOURCE_IDS = ("backslashxx_kernelsu", "susfs_sultan", "susfs_gki")


def validate_authoritative_results(report: WatchReport, source_filter: Optional[str] = None) -> None:
    """Fail closed unless run_all produced exactly the expected authoritative results.

    A full run must yield all three authoritative sources; a filtered run
    yields exactly the one filtered authoritative source (or, for a reference
    filter, no authoritative result but that reference result). A silently
    missing source must never look like a healthy NO_CHANGE run.
    """
    authoritative = [r.source_id for r in report.results if r.source_type == "authoritative"]
    if source_filter in AUTHORITATIVE_SOURCE_IDS:
        expected = [source_filter]
    elif source_filter:
        expected = []
        if [r.source_id for r in report.results].count(source_filter) != 1:
            raise RuntimeError(
                f"watch run_all produced no result for filtered source {source_filter!r}: "
                f"{[r.source_id for r in report.results]}"
            )
    else:
        expected = list(AUTHORITATIVE_SOURCE_IDS)
    if sorted(authoritative) != sorted(expected):
        raise RuntimeError(
            f"watch run_all authoritative results {sorted(authoritative)} "
            f"!= expected {sorted(expected)} (source_filter={source_filter!r})"
        )


def probe_accepted_commit_reachable(repository: str, commit: str, timeout: int = 60) -> bool:
    """True iff the accepted commit can still be fetched from its upstream.

    `git ls-remote` cannot query an arbitrary SHA, so probe with a shallow
    fetch of the exact commit into a throwaway repository. Any failure
    (orphaned by force-push, repo gone, network) counts as unreachable;
    callers surface it as a warning/escalation rather than guessing.
    """
    if not repository or not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        return False
    try:
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["git", "init", "-q", td], check=True, capture_output=True, timeout=timeout)
            subprocess.run(["git", "-C", td, "remote", "add", "origin", repository],
                           check=True, capture_output=True, timeout=timeout)
            # protocol.version=0 avoids GitLab/Gitaly protocol v2 overload (see checker).
            # Two attempts so one transient network failure is not an orphan alert.
            for _ in range(2):
                proc = subprocess.run(
                    ["git", "-c", "protocol.version=0", "-C", td,
                     "fetch", "--depth=1", "--no-tags", "origin", commit],
                    capture_output=True, timeout=timeout,
                )
                if proc.returncode == 0:
                    return True
            return False
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Accepted-commit reachability probe failed for %s @ %s: %s", repository, commit, exc)
        return False


def probe_accepted_reachability(
    state: Mapping,
    source_filter: Optional[str] = None,
    probe: Callable[[str, str], bool] = probe_accepted_commit_reachable,
) -> Tuple[Tuple[str, str], ...]:
    """Probe each authoritative accepted SHA; return (source_id, warning) pairs."""
    authoritative = state.get("sources", {}).get("authoritative", {})
    warnings = []
    for source_id in AUTHORITATIVE_SOURCE_IDS:
        if source_filter and source_id != source_filter:
            continue
        info = authoritative.get(source_id, {})
        repository, commit = info.get("repository", ""), info.get("commit", "")
        if not probe(repository, commit):
            warnings.append((
                source_id,
                f"{source_id}: accepted commit {commit or '<missing>'} is not reachable "
                f"from {repository or '<missing repository>'} (possible upstream force-push orphan)",
            ))
    return tuple(warnings)


def generate_markdown_summary(report: WatchReport, state_path: Path = Path(".github/upstream-state.json")) -> str:
    sources = json.loads(state_path.read_text(encoding="utf-8")).get("sources", {})
    lines = ["## 🛰️ Upstream Watch & Auto-Maintenance Report",
             f"- **Timestamp:** `{report.timestamp}`", ""]
    if report.accepted_warnings:
        lines.extend(["### ⚠️ Accepted Commit Reachability", ""])
        lines.extend(f"- {warning}" for warning in report.accepted_warnings)
        lines.append("")
    for result in report.results:
        info = sources.get(result.source_type, {}).get(result.source_id, {})
        lines.extend([render_source_identity(result, info), ""])
        if result.candidate_patch_name:
            lines.append(f"- Candidate: `{result.candidate_patch_name}`")
        if result.classification != WatchClassification.NO_CHANGE:
            lines.extend([f"<details><summary>Diagnostics: {result.source_id}</summary>", ""])
            if result.affected_files:
                lines.append("- Affected files: " + ", ".join(f"`{p}`" for p in result.affected_files))
            if result.affected_semantics:
                lines.append("- Affected semantics: " + ", ".join(result.affected_semantics))
            if result.details:
                lines.extend(["", "~~~", result.details, "~~~"])
            lines.extend(["", "</details>", ""])
    return "\n".join(lines)


# D4 (pending Ito): IRRELEVANT_CHANGE auto-advance is NOT enabled. This switch
# only records intent; enabling it does not dispatch until D4 is approved and
# the METADATA_ONLY promotion path is implemented.
def irrelevant_advance_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("XXKSU_IRRELEVANT_ADVANCE", "")).strip().lower() in ("1", "true", "yes")


def result_candidate_sha256(result):
    return result.candidate_sha256 or candidate_sha256(result.candidate_patch)


def result_idempotency_key(result) -> str:
    return idempotency_key(result.source_id, result.old_identity,
                           result.new_identity,
                           result_candidate_sha256(result))


def apply_circuit_breaker(results, ledger):
    """SAFE candidate whose dispatch identity already failed >=2x becomes a
    SEMANTIC_DRIFT escalation instead of being auto-dispatched again.
    Clearing (D5): manual production dispatch without a key (or with the
    explicit clear input) appends a source-scoped cleared entry via
    v2.watch.ledger; a recorded success for the key also resets the count."""
    guarded = []
    for r in results:
        if r.classification == WatchClassification.SAFE_REGEN_CANDIDATE:
            key = result_idempotency_key(r)
            if circuit_open(ledger, key):
                failures = dispatch_failure_count(ledger, key)
                logger.error("Dispatch circuit open for %s (%s failures, key %s); escalating",
                             r.source_id, failures, key[:12])
                r = replace(
                    r, classification=WatchClassification.SEMANTIC_DRIFT,
                    candidate_patch=None, candidate_patch_name=None,
                    details=(r.details + f" Dispatch suppressed: idempotency_key {key} "
                             f"already failed {failures} times (circuit breaker); "
                             "manual dispatch or ledger cleanup required.").strip())
        guarded.append(r)
    return tuple(guarded)


def build_dispatch_plan(report, ledger=()) -> dict:
    """Dispatch plan for SAFE candidates.

    Includes P1 precheck candidate SHAs (expected_*_candidate_sha256;
    production compares warning-only until Ito approves hard-fail) and P2
    idempotency keys / ledger entries. Additive keys; existing consumers
    ignore unknown keys.
    """
    plan = {
        "dispatch_11": False,
        "ksu_commit": None,
        "expected_candidate_sha256": None,
        "dispatch_51": False,
        "sultan_susfs_commit": None,
        "expected_sultan_candidate_sha256": None,
        "gki_susfs_commit": None,
        "expected_gki_candidate_sha256": None,
        "idempotency_keys": {},
        "dispatches": [],
        "ledger_entries": [],
        "irrelevant_advance_enabled": irrelevant_advance_enabled(),
        "irrelevant_changes": [r.source_id for r in report.results
                               if r.classification == WatchClassification.IRRELEVANT_CHANGE],
    }
    workflows = {"backslashxx_kernelsu": "generate-11-ksu-patch.yml",
                 "susfs_sultan": "generate-51-kernel-patches.yml",
                 "susfs_gki": "generate-51-kernel-patches.yml"}
    for r in report.results:
        if r.classification != WatchClassification.SAFE_REGEN_CANDIDATE:
            continue
        sha = result_candidate_sha256(r)
        if r.source_id == "backslashxx_kernelsu":
            plan["dispatch_11"] = True
            plan["ksu_commit"] = r.new_identity
            plan["expected_candidate_sha256"] = sha
        elif r.source_id in ("susfs_sultan", "susfs_gki"):
            target = r.source_id.removeprefix("susfs_")
            plan["dispatch_51"] = True
            plan[target + "_susfs_commit"] = r.new_identity
            plan[f"expected_{target}_candidate_sha256"] = sha
        else:
            continue
        key = result_idempotency_key(r)
        plan["idempotency_keys"][r.source_id] = key
        plan["dispatches"].append({
            "source_id": r.source_id, "workflow": workflows[r.source_id],
            "old_commit": r.old_identity, "new_commit": r.new_identity,
            "candidate_sha256": sha, "idempotency_key": key,
        })
        # Proposed dispatch record; watcher is read-only and does not persist
        # this itself -- production appends the outcome via v2.watch.ledger.
        plan["ledger_entries"].append({
            "idempotency_key": key, "source_id": r.source_id,
            "old_commit": r.old_identity, "new_commit": r.new_identity,
            "dispatched_at": report.timestamp, "result": "dispatched",
        })
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upstream Watch & Auto-Maintenance (Phase 1)")
    parser.add_argument("--state-file", type=Path, default=Path(".github/upstream-state.json"), help="Path to upstream state JSON")
    parser.add_argument("--repo-root", type=Path, default=Path("."), help="Path to repository root")
    parser.add_argument("--candidate-dir", type=Path, default=Path("candidate_patches"), help="Output directory for candidate patches")
    parser.add_argument("--escalate", action="store_true", help="Escalate failures to GitHub Issues labeled agy-required")
    parser.add_argument("--dry-run", action="store_true", help="Skip remote fetches (test mode)")
    parser.add_argument("--source", type=str, default=None, help="Filter check to a specific source ID")
    parser.add_argument("--json", action="store_true", help="Print report in JSON format")
    parser.add_argument("--no-dashboard", action="store_true", help="Skip updating permanent GitHub Issue dashboard")
    parser.add_argument("--fail-on-drift", action="store_true",
                        help="Exit non-zero when any SEMANTIC/ANCHOR/REFERENCE drift, source-identity "
                             "error, or unreachable accepted commit is present (watcher workflow); "
                             "dispatch.json is still written first so dispatch can proceed")

    args = parser.parse_args(argv)

    # P3 provenance precheck: incoherent accepted records fail closed
    # before any classification/dispatch, so a hand-edited state field can
    # never be laundered into a SAFE dispatch. Read-only.
    from ..manifests.advance import verify_provenance
    provenance_ok, provenance_errors = verify_provenance(args.repo_root)
    if not provenance_ok:
        logger.error("Provenance verification failed; refusing to watch/dispatch: %s",
                     provenance_errors)
        return 1

    watcher = UpstreamWatcher(repo_root=args.repo_root, state_path=args.state_file)
    logger.info("Running upstream watch checks (dry_run=%s, source=%s)...", args.dry_run, args.source)
    report = watcher.run_all(fetch_remote=not args.dry_run, source_filter=args.source)
    validate_authoritative_results(report, args.source)

    # Daily accepted-commit reachability probe (skipped offline/dry-run).
    accepted_warnings: Tuple[Tuple[str, str], ...] = ()
    if not args.dry_run:
        state = json.loads(args.state_file.read_text(encoding="utf-8"))
        accepted_warnings = probe_accepted_reachability(state, args.source)
        for _, warning in accepted_warnings:
            logger.warning("Accepted commit unreachable: %s", warning)
        if accepted_warnings:
            report = WatchReport(
                results=report.results,
                timestamp=report.timestamp,
                escalations=report.escalations,
                accepted_warnings=tuple(warning for _, warning in accepted_warnings),
            )

    # P2 failure circuit breaker, from the optional state dispatch_ledger
    # (absent in old state files == empty == never open).
    try:
        ledger = dispatch_ledger(json.loads(args.state_file.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.warning("Could not read dispatch_ledger from %s: %s", args.state_file, exc)
        ledger = ()
    guarded = apply_circuit_breaker(report.results, ledger)
    if guarded != report.results:
        report = WatchReport(results=guarded, timestamp=report.timestamp,
                             escalations=report.escalations,
                             accepted_warnings=report.accepted_warnings)
    if irrelevant_advance_enabled():
        logger.warning("XXKSU_IRRELEVANT_ADVANCE set but D4 auto-advance is not "
                       "implemented/enabled; IRRELEVANT_CHANGE will not dispatch.")

    # Save candidate patches
    if report.has_candidates:
        args.candidate_dir.mkdir(parents=True, exist_ok=True)
        for r in report.results:
            if r.candidate_patch and r.candidate_patch_name:
                cand_path = args.candidate_dir / r.candidate_patch_name
                cand_path.write_text(r.candidate_patch, encoding="utf-8")
                logger.info("Saved candidate patch to %s", cand_path)

    # Written before escalation/dashboard/exit-code handling so that a
    # classification failure in one source cannot suppress dispatch of a
    # safe candidate from another (workflow dispatch step uses always()).
    dispatch_plan = build_dispatch_plan(report, ledger)
    if dispatch_plan["dispatch_11"] or dispatch_plan["dispatch_51"]:
        args.candidate_dir.mkdir(parents=True, exist_ok=True)
        dispatch_file = args.candidate_dir / "dispatch.json"
        dispatch_file.write_text(json.dumps(dispatch_plan, indent=2) + "\n", encoding="utf-8")
        logger.info("Wrote pipeline dispatch plan to %s: %s", dispatch_file, dispatch_plan)

    # Handle escalations
    escalations = []
    escalation_failed = False
    if args.escalate:
        repo_slug = os.environ.get("GITHUB_REPOSITORY", "yapixel/xxksu_susfs_patch")
        for r in report.results:
            if r.requires_escalation():
                issue_url = escalate_issue(r, repo=repo_slug)
                if issue_url:
                    escalations.append({"source_id": r.source_id, "url": issue_url})
                else:
                    logger.error("Failed to create/update escalation issue for %s", r.source_id)
                    escalation_failed = True
            else:
                close_resolved_issues(r, repo=repo_slug)
        # Unreachable accepted commits escalate under their own source id so
        # a later reachable NO_CHANGE run closes the issue via the loop above.
        state_sources = json.loads(args.state_file.read_text(encoding="utf-8")).get("sources", {})
        for source_id, warning in accepted_warnings:
            info = state_sources.get("authoritative", {}).get(source_id, {})
            synthetic = SourceResult(
                source_id=source_id,
                source_type="authoritative",
                classification=WatchClassification.SOURCE_IDENTITY_ERROR,
                old_identity=info.get("commit", ""),
                new_identity=info.get("commit", ""),
                old_content_hash=info.get("relevant_content_hash", ""),
                new_content_hash=info.get("relevant_content_hash", ""),
                details=warning,
                reproduction_command="PYTHONPATH=.github/scripts python3 -m v2.watch.cli --source " + source_id,
            )
            issue_url = escalate_issue(synthetic, repo=repo_slug)
            if issue_url:
                escalations.append({"source_id": source_id, "url": issue_url})
            else:
                logger.error("Failed to create/update accepted-reachability issue for %s", source_id)
                escalation_failed = True

    if escalations:
        report = WatchReport(results=report.results, timestamp=report.timestamp,
                             escalations=tuple(escalations),
                             accepted_warnings=report.accepted_warnings)

    # Output
    summary_md = generate_markdown_summary(report, args.state_file)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(summary_md + "\n")

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(summary_md)

    # Sync permanent GitHub Issue dashboard (every run, including NO_CHANGE,
    # so its last_watch_at heartbeat advances daily).
    if not args.no_dashboard:
        repo_slug = os.environ.get("GITHUB_REPOSITORY", "yapixel/xxksu_susfs_patch")
        from .dashboard import sync_dashboard_issue
        try:
            dashboard_url, created = sync_dashboard_issue(
                report=report,
                repo=repo_slug,
                repo_root=args.repo_root,
                dry_run=args.dry_run,
            )
            if dashboard_url:
                logger.info("Upstream watch dashboard synchronized: %s (created=%s)", dashboard_url, created)
        except Exception as exc:
            logger.error("Failed to synchronize upstream watch dashboard: %s", exc)
            return 1

    # Verify patches manifest consistency
    from ..manifests.patch_manifest import verify_patch_manifest
    manifest_ok, manifest_errs = verify_patch_manifest()
    if not manifest_ok:
        logger.error("patches/manifest.json verification failed: %s", manifest_errs)
        return 1

    if escalation_failed:
        return 1
    # Non-green watcher semantics: any escalation-class classification
    # (SEMANTIC/ANCHOR/REFERENCE/SOURCE_IDENTITY) or unreachable accepted
    # commit fails the watcher run. Opt-in via --fail-on-drift so the
    # production workflows' dashboard-sync invocation stays green on drift
    # unrelated to the delivery it just made.
    if args.fail_on_drift and report.has_failures:
        logger.error("Watcher failures present (fail-on-drift): %s",
                     [r.source_id for r in report.results if r.requires_escalation()]
                     + list(report.accepted_warnings))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
