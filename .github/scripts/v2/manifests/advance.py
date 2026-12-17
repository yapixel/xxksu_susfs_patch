"""Provenance verification and the independent accepted-revision advance entry.

SAFE_REGEN_DESIGN section 5.1 (P3): provenance advancement already happens
atomically inside the production pipeline (``_plan_metadata_updates`` +
``_publish_metadata``); this module adds the missing independent entry point
and a read-only consistency check, without changing the publication topology
(watcher -> production Actions -> direct push). It never publishes patches:
``--apply`` is a metadata-only promotion and refuses when the validated
candidate bytes would change, because byte changes belong to the production
pipeline's generation/validation/delivery chain.

Advancing to a new commit requires the same evidence the pipeline plans
from, never hand-edited state fields:

- ``backslashxx_kernelsu``: ``--source-tree`` clean xxKSU checkout at the
  target commit (bundle/tracked hashes/tree/archive advance from it).
- ``susfs_sultan`` / ``susfs_gki``: ``--evidence-dir`` validator candidate
  directory carrying ``susfs-acceptance.json`` evidence (see
  ``pipeline._write_susfs_acceptance``) plus the candidate patch file.

Without evidence, advancing to a different commit fails closed; advancing to
the already-accepted commit is a no-op plan. ``policy.reviewed_revision``
is never advanced here (AGENTS.md hard constraint) and any plan touching it,
or any file outside the per-source whitelist, is rejected before writing.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Mapping, Optional, Sequence

from ..source.bundle import load_source_bundle
from .patch_manifest import get_repo_root

STATE_REL = Path(".github/upstream-state.json")
MANIFEST_REL = Path("patches/manifest.json")
POLICY_OBJECT_REL = Path(".github/fixtures/v2/patch11-policy-commit.txt")

# source_id -> (patch_id, baseline target dir, baseline lineage field,
#               Patch 50 fixture dir or None)
SOURCES = {
    "backslashxx_kernelsu": ("xxksu-patch11", "xxksu", "upstream", None),
    "susfs_sultan": ("sultan-android14-6.1-patch51", "sultan-android14-6.1", "susfs", "sultan"),
    "susfs_gki": ("gki-android16-6.12-r38-patch51", "gki-android16-6.12", "susfs", "r38"),
}

# Files an advance plan (plus the manifest _publish_metadata resynchronizes)
# may touch, per source. Mirrors the production delivery file sets
# (SAFE_REGEN_DESIGN section 4.2); scripts, workflows, policy objects and
# the patch artifacts themselves are deliberately absent.
PLAN_WHITELIST = {
    "backslashxx_kernelsu": frozenset({
        Path("patches/xxksu/BASELINE.json"), STATE_REL, MANIFEST_REL,
        Path(".github/fixtures/v2/v29-baselines/xxksu.json"),
    }),
    "susfs_sultan": frozenset({
        Path("patches/sultan-android14-6.1/BASELINE.json"), STATE_REL, MANIFEST_REL,
        Path(".github/fixtures/sultan/50_add_susfs_in_gki-android14-6.1.patch"),
        Path(".github/fixtures/sultan/susfs-source-commit.txt"),
        Path(".github/fixtures/sultan/stat-compile/provenance.json"),
        Path(".github/fixtures/v2/v29-baselines/sultan-android14-6.1.json"),
    }),
    "susfs_gki": frozenset({
        Path("patches/gki-android16-6.12/BASELINE.json"), STATE_REL, MANIFEST_REL,
        Path(".github/fixtures/r38/50_add_susfs_in_gki-android16-6.12.patch"),
        Path(".github/fixtures/r38/susfs-source-commit.txt"),
    }),
}


class ProvenanceError(RuntimeError):
    """Provenance records disagree, or an advance plan is not admissible."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _commit_object_id(raw: bytes) -> str:
    return hashlib.sha1(b"commit " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def _composite_hash(tracked_files: Mapping[str, str]) -> str:
    # Must match v2.watch.checker.compute_composite_hash (kept local to
    # avoid an import cycle: pipeline -> advance, checker -> pipeline users).
    canonical = json.dumps(dict(sorted(tracked_files.items())), sort_keys=True)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_json(root: Path, rel: Path, errors: list[str]):
    try:
        return json.loads((root / rel).read_bytes())
    except (OSError, ValueError) as exc:
        errors.append(f"{rel}: cannot load JSON record: {exc}")
        return None


def verify_provenance(repo_root: Optional[Path] = None) -> tuple[bool, list[str]]:
    """Read-only coherence check of the authoritative provenance records.

    Checks, per authoritative source: state commit == BASELINE
    resolved_commit (and repository); relevant_content_hash == composite of
    tracked_files; tracked hashes agree with the retained source bundle
    where the bundle is that source's snapshot (xxKSU bundle files, Sultan
    SuSFS core; the GKI bundle is r38 target context, not SuSFS content, so
    its tracked core files have no local snapshot to compare against);
    retained_file_hashes == bundle contents and bundle identity matches;
    fixture Patch 50 hash == tracked record. (The retained SuSFS commit
    objects are authenticated where they are consumed -- generation,
    acceptance-evidence reading, clean-room -- not duplicated here.)
    Globally: manifest SHA ==
    production patch bytes == BASELINE patch_sha256, and
    policy.reviewed_revision authenticates against the retained policy
    commit object. Returns (ok, errors); never writes.
    """
    root = get_repo_root(repo_root)
    errors: list[str] = []
    state = _load_json(root, STATE_REL, errors)
    manifest = _load_json(root, MANIFEST_REL, errors)
    if state is None or manifest is None:
        return False, errors
    authoritative = state.get("sources", {}).get("authoritative", {})
    manifest_by_id = {e.get("id"): e for e in manifest.get("patches", [])}

    for source_id, (patch_id, target, field, fixture_dir) in SOURCES.items():
        info = authoritative.get(source_id)
        baseline = _load_json(root, Path(f"patches/{target}/BASELINE.json"), errors)
        if info is None:
            errors.append(f"{source_id}: missing from {STATE_REL} authoritative sources")
            continue
        if baseline is None:
            continue
        lineage = baseline.get(field, {})
        commit = info.get("commit", "")
        if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
            errors.append(f"{source_id}: state commit is not an immutable SHA: {commit!r}")
        if commit != lineage.get("resolved_commit"):
            errors.append(
                f"{source_id}: state commit {commit} != BASELINE {field}.resolved_commit "
                f"{lineage.get('resolved_commit')}")
        if (info.get("repository", "").removesuffix(".git")
                != lineage.get("repository", "").removesuffix(".git")):
            errors.append(f"{source_id}: state repository != BASELINE {field}.repository")

        tracked = info.get("tracked_files", {})
        if info.get("relevant_content_hash") != _composite_hash(tracked):
            errors.append(f"{source_id}: relevant_content_hash != composite of tracked_files")

        # Retained bundle: contents, retained hashes, identity, tracked subset.
        bundle_rel = Path(baseline.get("source_bundle", {}).get("artifact_path", ""))
        try:
            bundle = load_source_bundle(root / bundle_rel)
        except Exception as exc:  # missing/corrupt snapshot is incoherence
            errors.append(f"{source_id}: cannot load source bundle {bundle_rel}: {exc}")
            bundle = None
        if bundle is not None:
            contents = {f.path: f.content for f in bundle.files}
            retained = {p: "sha256:" + _sha256(c.encode()) for p, c in contents.items()}
            if baseline.get("retained_file_hashes") != retained:
                errors.append(f"{source_id}: retained_file_hashes != source bundle contents")
            if str(bundle.identity) != baseline.get("source_bundle", {}).get("identity"):
                errors.append(f"{source_id}: source bundle identity != BASELINE record")
            # Tracked paths present in the bundle under their bundle name:
            # xxKSU paths are identical; Sultan core drops kernel_patches/.
            # GKI tracked core is excluded: its bundle is target context.
            if source_id != "susfs_gki":
                for rel, expected in tracked.items():
                    bundle_rel_path = rel.removeprefix("kernel_patches/")
                    if bundle_rel_path in contents and retained[bundle_rel_path] != expected:
                        errors.append(
                            f"{source_id}: tracked hash for {rel} != source bundle content")

        if fixture_dir is not None:
            patch_50 = lineage.get("patch_50", "")
            fixture_rel = Path(f".github/fixtures/{fixture_dir}/{patch_50}")
            try:
                fixture_sha = "sha256:" + _sha256((root / fixture_rel).read_bytes())
            except OSError as exc:
                errors.append(f"{source_id}: cannot read Patch 50 fixture {fixture_rel}: {exc}")
            else:
                if fixture_sha != tracked.get("kernel_patches/" + patch_50):
                    errors.append(
                        f"{source_id}: Patch 50 fixture {fixture_rel} hash != tracked record")
        # Manifest SHA == production bytes == BASELINE patch record.
        entry = manifest_by_id.get(patch_id)
        key = "patch_11" if patch_id == "xxksu-patch11" else "patch_51"
        record = baseline.get(key, {})
        if entry is None:
            errors.append(f"{patch_id}: missing from {MANIFEST_REL}")
            continue
        patch_rel = Path(entry.get("relative_path", ""))
        try:
            patch_sha = _sha256((root / patch_rel).read_bytes())
        except OSError as exc:
            errors.append(f"{patch_id}: cannot read production patch {patch_rel}: {exc}")
            continue
        if entry.get("sha256") != patch_sha:
            errors.append(f"{patch_id}: manifest SHA != production patch bytes {patch_rel}")
        if record.get("patch_sha256", "").removeprefix("sha256:") != patch_sha:
            errors.append(f"{patch_id}: BASELINE {key}.patch_sha256 != production patch bytes")
        if record.get("patch_file") != entry.get("relative_path"):
            errors.append(f"{patch_id}: BASELINE {key}.patch_file != manifest relative_path")

    # Patch 11 policy reviewed_revision vs retained commit object. This is
    # the record that must never auto-advance; verify it, never move it.
    xxksu = _load_json(root, Path("patches/xxksu/BASELINE.json"), errors)
    if xxksu is not None:
        reviewed = xxksu.get("policy", {}).get("reviewed_revision", {})
        if Path(reviewed.get("commit_object", "")) != POLICY_OBJECT_REL:
            errors.append(
                f"policy.reviewed_revision.commit_object != {POLICY_OBJECT_REL}")
        try:
            raw = (root / POLICY_OBJECT_REL).read_bytes()
        except OSError as exc:
            errors.append(f"cannot read policy commit object {POLICY_OBJECT_REL}: {exc}")
        else:
            if _commit_object_id(raw) != reviewed.get("resolved_commit"):
                errors.append(
                    "policy.reviewed_revision.resolved_commit does not authenticate "
                    f"against {POLICY_OBJECT_REL}")
    return not errors, errors


def assert_provenance(repo_root: Optional[Path] = None) -> None:
    """Fail-closed wrapper for watcher/pipeline/clean-room mount points."""
    ok, errors = verify_provenance(repo_root)
    if not ok:
        raise ProvenanceError(
            "provenance verification failed:\n" + "\n".join(f"  - {e}" for e in errors))


def validate_plan(source_id: str, updates: Mapping[Path, bytes], repo_root: Path) -> None:
    """Reject plans outside the whitelist or touching reviewed_revision."""
    if source_id not in SOURCES:
        raise ProvenanceError(f"unknown source {source_id!r}; valid: {sorted(SOURCES)}")
    outside = sorted(str(p) for p in updates if p not in PLAN_WHITELIST[source_id])
    if outside:
        raise ProvenanceError(
            f"advance plan for {source_id} touches files outside the whitelist: {outside}")
    baseline_rel = Path(f"patches/{SOURCES[source_id][1]}/BASELINE.json")
    if baseline_rel in updates:
        before = json.loads((repo_root / baseline_rel).read_bytes())
        after = json.loads(updates[baseline_rel])
        if after.get("policy") != before.get("policy"):
            raise ProvenanceError(
                "advance plan would change BASELINE policy (reviewed_revision "
                "never auto-advances)")


def _leaf_changes(before, after, prefix: str = "") -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(set(before) | set(after)):
            changes += _leaf_changes(before.get(key), after.get(key),
                                     f"{prefix}.{key}" if prefix else key)
        return changes
    return [] if before == after else [prefix or "<root>"]


def describe_plan(updates: Mapping[Path, bytes], repo_root: Path) -> list[str]:
    """Per-file diff summary lines for a plan (read-only)."""
    lines = []
    for rel in sorted(updates, key=str):
        new = updates[rel]
        path = repo_root / rel
        old = path.read_bytes() if path.is_file() else b""
        summary = f"  {rel}: {len(old)} -> {len(new)} bytes"
        try:
            changed = _leaf_changes(json.loads(old), json.loads(new))
        except ValueError:
            diff = difflib.unified_diff(
                old.decode("utf-8", "replace").splitlines(),
                new.decode("utf-8", "replace").splitlines(), lineterm="")
            added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
            # Recompute removals from a fresh diff; the generator is spent.
            diff = difflib.unified_diff(
                old.decode("utf-8", "replace").splitlines(),
                new.decode("utf-8", "replace").splitlines(), lineterm="")
            removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
            summary += f", +{added}/-{removed} lines"
        else:
            shown = ", ".join(changed[:12]) + (", ..." if len(changed) > 12 else "")
            summary += f", changed keys: {shown or 'none (formatting)'}"
        lines.append(summary)
    return lines


def plan_advance(source_id: str, commit: str, repo_root: Path, *,
                 source_tree: Optional[Path] = None,
                 evidence_dir: Optional[Path] = None) -> tuple[dict[Path, bytes], str]:
    """Plan (never write) advancing one source to ``commit``.

    Returns (updates, candidate_state) where candidate_state is
    "FULL_STATE_NOOP", "METADATA_ONLY_PROMOTION", or "PATCH_PROMOTION"
    (the last only as a dry-run classification: applying it is refused).
    Reuses pipeline._plan_metadata_updates with the current production
    patch SHA, so patch bytes are never part of an advance plan.
    """
    from .. import pipeline  # lazy: pipeline imports verify_provenance

    if source_id not in SOURCES:
        raise ProvenanceError(f"unknown source {source_id!r}; valid: {sorted(SOURCES)}")
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        raise ProvenanceError(f"commit must be an exact 40-hex SHA, not a ref: {commit!r}")
    patch_id, target, field, _ = SOURCES[source_id]
    state = json.loads((repo_root / STATE_REL).read_bytes())
    accepted = state["sources"]["authoritative"][source_id]["commit"]
    baseline = json.loads((repo_root / f"patches/{target}/BASELINE.json").read_bytes())
    key = "patch_11" if patch_id == "xxksu-patch11" else "patch_51"
    current_sha = baseline[key]["patch_sha256"].removeprefix("sha256:")

    if commit == accepted:
        return {}, "FULL_STATE_NOOP"

    candidate_state = "METADATA_ONLY_PROMOTION"
    if source_id == "backslashxx_kernelsu":
        if source_tree is None:
            raise ProvenanceError(
                "advancing backslashxx_kernelsu requires --source-tree <clean xxKSU "
                "checkout at the target commit>; tracked hashes and the source "
                "bundle cannot be fabricated from the commit alone")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=source_tree,
                              capture_output=True, text=True)
        if head.returncode != 0 or head.stdout.strip() != commit:
            raise ProvenanceError(
                f"--source-tree HEAD {head.stdout.strip()!r} != target commit {commit}")
        candidate_text = pipeline.generate_patch11_from_tree(Path(source_tree), repo_root)
        if _sha256(candidate_text.encode()) != current_sha:
            candidate_state = "PATCH_PROMOTION"
        updates = pipeline._plan_metadata_updates(
            {patch_id: current_sha}, {patch_id: commit}, repo_root,
            source_tree=Path(source_tree),
            candidate_sizes={patch_id: len(candidate_text.encode())})
    else:
        if evidence_dir is None:
            raise ProvenanceError(
                f"advancing {source_id} requires --evidence-dir <validator candidate "
                "directory with susfs-acceptance.json>; fixture/tracked records "
                "cannot be fabricated from the commit alone")
        evidence_dir = Path(evidence_dir)
        record = json.loads((evidence_dir / pipeline.SUSFS_ACCEPTANCE).read_bytes())
        if record.get("commit") != commit:
            raise ProvenanceError(
                f"evidence commit {record.get('commit')} != target commit {commit}")
        candidate_path = evidence_dir / pipeline.TARGET_PATCH_NAMES[patch_id]
        if not candidate_path.is_file():
            raise ProvenanceError(
                f"evidence dir lacks candidate patch {candidate_path.name}; "
                "cannot prove patch bytes are unchanged")
        candidate_bytes = candidate_path.read_bytes()
        if _sha256(candidate_bytes) != current_sha:
            candidate_state = "PATCH_PROMOTION"
        updates = pipeline._plan_metadata_updates(
            {patch_id: current_sha}, {patch_id: commit}, repo_root,
            susfs_dirs={patch_id: evidence_dir},
            candidate_sizes={patch_id: len(candidate_bytes)})

    validate_plan(source_id, updates, repo_root)
    return updates, candidate_state


def apply_advance(source_id: str, commit: str, repo_root: Path, *,
                  source_tree: Optional[Path] = None,
                  evidence_dir: Optional[Path] = None) -> tuple[dict[Path, bytes], str, list[str]]:
    """Atomically apply a metadata-only advance plan, or write nothing.

    Current records must verify before, the plan must be metadata-only,
    and the result must verify after; any failure restores every touched
    file (plan files plus the resynchronized manifest) byte-for-byte.
    """
    from .. import pipeline

    assert_provenance(repo_root)
    updates, candidate_state = plan_advance(
        source_id, commit, repo_root, source_tree=source_tree, evidence_dir=evidence_dir)
    if candidate_state == "PATCH_PROMOTION":
        raise ProvenanceError(
            "candidate patch bytes would change; byte promotion belongs to the "
            "production pipeline, not the metadata advance entry")
    lines = describe_plan(updates, repo_root)  # before writing, for reporting
    if not updates:
        return updates, candidate_state, lines
    touched = sorted(set(updates) | {MANIFEST_REL}, key=str)
    snapshot = {rel: (repo_root / rel).read_bytes() if (repo_root / rel).is_file() else None
                for rel in touched}
    try:
        pipeline._publish_metadata(updates, repo_root)
        assert_provenance(repo_root)
    except Exception:
        for rel, original in snapshot.items():
            if original is None:
                (repo_root / rel).unlink(missing_ok=True)
            else:
                (repo_root / rel).write_bytes(original)
        raise
    return updates, candidate_state, lines


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Advance one accepted provenance record (plan-first, metadata-only)")
    parser.add_argument("--source", required=True, choices=sorted(SOURCES),
                        help="Authoritative source id")
    parser.add_argument("--commit", required=True, help="Exact 40-hex target commit SHA")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="Print the advance plan; write nothing")
    mode.add_argument("--apply", action="store_true",
                      help="Atomically apply a metadata-only advance plan")
    parser.add_argument("--source-tree", type=Path, default=None,
                        help="Clean xxKSU checkout at --commit (backslashxx_kernelsu)")
    parser.add_argument("--evidence-dir", type=Path, default=None,
                        help="Validator candidate dir with susfs-acceptance.json (SuSFS sources)")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root")
    args = parser.parse_args(argv)
    repo_root = get_repo_root(args.repo_root)
    try:
        if args.dry_run:
            updates, candidate_state = plan_advance(
                args.source, args.commit, repo_root,
                source_tree=args.source_tree, evidence_dir=args.evidence_dir)
            lines = describe_plan(updates, repo_root)
            verb = "plan (dry-run, nothing written)"
        else:
            updates, candidate_state, lines = apply_advance(
                args.source, args.commit, repo_root,
                source_tree=args.source_tree, evidence_dir=args.evidence_dir)
            verb = "applied"
    except Exception as exc:
        print(f"advance FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"advance {args.source} -> {args.commit}: {candidate_state} {verb}")
    if updates:
        print(f"files ({len(updates)}):")
        print("\n".join(lines))
    else:
        print("files (0): already at the accepted commit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
