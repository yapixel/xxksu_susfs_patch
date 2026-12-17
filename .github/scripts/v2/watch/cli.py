"""CLI driver for upstream watch, candidate generation, and issue escalation."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import sys

from .checker import UpstreamWatcher
from .escalation import close_resolved_issues, escalate_issue
from .dashboard import render_source_identity
from .model import WatchClassification, WatchReport

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def generate_markdown_summary(report: WatchReport, state_path: Path = Path(".github/upstream-state.json")) -> str:
    sources = json.loads(state_path.read_text(encoding="utf-8")).get("sources", {})
    lines = ["## 🛰️ Upstream Watch & Auto-Maintenance Report",
             f"- **Timestamp:** `{report.timestamp}`", ""]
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


def build_dispatch_plan(report: WatchReport) -> dict:
    """Dispatch plan for SAFE candidates, incl. precheck candidate SHAs (P1).

    expected_*_candidate_sha256 is the watcher precheck candidate SHA-256;
    production workflows receive it as an optional input and compare against
    their own generated candidate (warning-only until Ito approves hard-fail).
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
    }
    for r in report.results:
        if r.classification != WatchClassification.SAFE_REGEN_CANDIDATE:
            continue
        sha = r.candidate_sha256 or (
            hashlib.sha256(r.candidate_patch.encode("utf-8")).hexdigest()
            if r.candidate_patch else None
        )
        if r.source_id == "backslashxx_kernelsu":
            plan["dispatch_11"] = True
            plan["ksu_commit"] = r.new_identity
            plan["expected_candidate_sha256"] = sha
        elif r.source_id in ("susfs_sultan", "susfs_gki"):
            target = r.source_id.removeprefix("susfs_")
            plan["dispatch_51"] = True
            plan[target + "_susfs_commit"] = r.new_identity
            plan[f"expected_{target}_candidate_sha256"] = sha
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

    args = parser.parse_args(argv)

    watcher = UpstreamWatcher(repo_root=args.repo_root, state_path=args.state_file)
    logger.info("Running upstream watch checks (dry_run=%s, source=%s)...", args.dry_run, args.source)
    report = watcher.run_all(fetch_remote=not args.dry_run, source_filter=args.source)

    # Save candidate patches
    if report.has_candidates:
        args.candidate_dir.mkdir(parents=True, exist_ok=True)
        for r in report.results:
            if r.candidate_patch and r.candidate_patch_name:
                cand_path = args.candidate_dir / r.candidate_patch_name
                cand_path.write_text(r.candidate_patch, encoding="utf-8")
                logger.info("Saved candidate patch to %s", cand_path)

    dispatch_plan = build_dispatch_plan(report)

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

    if escalations:
        report = WatchReport(results=report.results, timestamp=report.timestamp, escalations=tuple(escalations))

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

    # Sync permanent GitHub Issue dashboard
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

    return 1 if escalation_failed else 0


if __name__ == "__main__":
    sys.exit(main())
