"""P3 provenance advance entry + verify_provenance (SAFE_REGEN_DESIGN 5.1).

Covers: current records verify green; a single corrupted field is detected;
dry-run plans without writing; metadata-only apply advances state/BASELINE/
manifest atomically (and rolls back on publish failure); plans outside the
whitelist or touching reviewed_revision are rejected; advancing without
evidence fails closed.
"""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from v2.manifests.advance import (
    PLAN_WHITELIST, ProvenanceError, apply_advance, describe_plan, main,
    plan_advance, validate_plan, verify_provenance,
)
from v2.source.baseline import load_authoritative_bundle

REAL_ROOT = Path(__file__).resolve().parents[4]


def copy_repo(root: Path) -> Path:
    (root / ".github").mkdir(parents=True)
    shutil.copytree(REAL_ROOT / ".github" / "fixtures", root / ".github" / "fixtures")
    shutil.copyfile(REAL_ROOT / ".github" / "upstream-state.json",
                    root / ".github" / "upstream-state.json")
    shutil.copytree(REAL_ROOT / "patches", root / "patches")
    return root


def snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def make_xxksu_tree(root: Path) -> tuple[Path, str]:
    """Clean xxKSU checkout: bundle contents + dependency surfaces, one drifted."""
    tree = root / "clean_ksu"
    bundle = load_authoritative_bundle("xxksu", REAL_ROOT)
    files = {f.path: f.content for f in bundle.files}
    state = json.loads((REAL_ROOT / ".github/upstream-state.json").read_text())
    for rel in state["sources"]["authoritative"]["backslashxx_kernelsu"]["tracked_files"]:
        files.setdefault(rel, f"/* {rel} */\n")
    # Dependency-surface drift only: canonical generation inputs unchanged,
    # so candidate Patch 11 bytes are identical (metadata-only advance).
    files["kernel/kernel_compat.h"] += "/* accepted drift */\n"
    for rel, content in files.items():
        path = tree / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git = lambda *args: subprocess.run(
        ["git", *args], cwd=tree, check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "accepted")
    return tree, git("rev-parse", "HEAD")


class TestVerifyProvenance(unittest.TestCase):
    def test_current_records_verify_green(self):
        ok, errors = verify_provenance(REAL_ROOT)
        self.assertTrue(ok, errors)

    def test_single_corrupted_field_is_detected(self):
        def corrupt_state_commit(root):
            path = root / ".github/upstream-state.json"
            data = json.loads(path.read_text())
            data["sources"]["authoritative"]["susfs_gki"]["commit"] = "a" * 40
            path.write_text(json.dumps(data, indent=2) + "\n")

        def corrupt_tracked_hash(root):
            # Recompute the composite too, so only the bundle check can catch it.
            from v2.watch.checker import compute_composite_hash
            path = root / ".github/upstream-state.json"
            data = json.loads(path.read_text())
            info = data["sources"]["authoritative"]["backslashxx_kernelsu"]
            info["tracked_files"]["kernel/ksu.c"] = "sha256:" + "0" * 64
            info["relevant_content_hash"] = compute_composite_hash(info["tracked_files"])
            path.write_text(json.dumps(data, indent=2) + "\n")

        def corrupt_manifest_sha(root):
            path = root / "patches/manifest.json"
            data = json.loads(path.read_text())
            data["patches"][0]["sha256"] = "0" * 64
            path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")

        def corrupt_patch50_fixture(root):
            path = root / ".github/fixtures/sultan/50_add_susfs_in_gki-android14-6.1.patch"
            path.write_bytes(path.read_bytes() + b"\n")

        def corrupt_reviewed_revision(root):
            path = root / "patches/xxksu/BASELINE.json"
            data = json.loads(path.read_text())
            data["policy"]["reviewed_revision"]["resolved_commit"] = "b" * 40
            path.write_text(json.dumps(data, indent=2) + "\n")

        for name, corrupt in [
                ("state_commit", corrupt_state_commit),
                ("tracked_hash", corrupt_tracked_hash),
                ("manifest_sha", corrupt_manifest_sha),
                ("patch50_fixture", corrupt_patch50_fixture),
                ("reviewed_revision", corrupt_reviewed_revision)]:
            with self.subTest(corruption=name), tempfile.TemporaryDirectory() as tmp:
                root = copy_repo(Path(tmp))
                self.assertTrue(verify_provenance(root)[0])
                corrupt(root)
                ok, errors = verify_provenance(root)
                self.assertFalse(ok)
                self.assertTrue(errors)


class TestAdvanceXxksu(unittest.TestCase):
    def setUp(self):
        archive = patch("v2.pipeline._archive_sha256", return_value="f" * 64)
        archive.start()
        self.addCleanup(archive.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = copy_repo(Path(self.tmp.name) / "repo")
        self.tree, self.commit = make_xxksu_tree(Path(self.tmp.name))

    def test_dry_run_plan_writes_nothing(self):
        before = snapshot(self.root)
        updates, state = plan_advance(
            "backslashxx_kernelsu", self.commit, self.root, source_tree=self.tree)
        self.assertEqual(state, "METADATA_ONLY_PROMOTION")
        self.assertIn(Path(".github/upstream-state.json"), updates)
        self.assertIn(Path("patches/xxksu/BASELINE.json"), updates)
        self.assertTrue(set(updates) <= PLAN_WHITELIST["backslashxx_kernelsu"])
        self.assertNotIn(Path(".github/fixtures/v2/patch11-policy-commit.txt"), updates)
        lines = describe_plan(updates, self.root)
        self.assertTrue(any("upstream-state.json" in line and "commit" in line
                            for line in lines), lines)
        self.assertEqual(snapshot(self.root), before)
        # CLI dry-run agrees and also writes nothing.
        rc = main(["--source", "backslashxx_kernelsu", "--commit", self.commit,
                   "--source-tree", str(self.tree), "--repo-root", str(self.root),
                   "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertEqual(snapshot(self.root), before)

    def test_apply_advances_atomically_and_verifies(self):
        reviewed_before = json.loads(
            (self.root / "patches/xxksu/BASELINE.json").read_text()
        )["policy"]["reviewed_revision"]
        updates, state, _ = apply_advance(
            "backslashxx_kernelsu", self.commit, self.root, source_tree=self.tree)
        self.assertEqual(state, "METADATA_ONLY_PROMOTION")
        self.assertTrue(updates)
        state_data = json.loads((self.root / ".github/upstream-state.json").read_text())
        info = state_data["sources"]["authoritative"]["backslashxx_kernelsu"]
        self.assertEqual(info["commit"], self.commit)
        compat = (self.tree / "kernel/kernel_compat.h").read_bytes()
        self.assertEqual(info["tracked_files"]["kernel/kernel_compat.h"],
                         "sha256:" + hashlib.sha256(compat).hexdigest())
        baseline = json.loads((self.root / "patches/xxksu/BASELINE.json").read_text())
        self.assertEqual(baseline["upstream"]["resolved_commit"], self.commit)
        self.assertEqual(baseline["policy"]["reviewed_revision"], reviewed_before)
        manifest = json.loads((self.root / "patches/manifest.json").read_text())
        entry = next(e for e in manifest["patches"] if e["id"] == "xxksu-patch11")
        self.assertEqual(entry["target_lineage"]["commit"], self.commit)
        ok, errors = verify_provenance(self.root)
        self.assertTrue(ok, errors)
        # Re-advancing to the same commit is a no-op.
        updates, state, _ = apply_advance(
            "backslashxx_kernelsu", self.commit, self.root, source_tree=self.tree)
        self.assertEqual((updates, state), ({}, "FULL_STATE_NOOP"))

    def test_apply_rolls_back_on_publish_failure(self):
        before = snapshot(self.root)

        def partial_publish(updates, repo_root):
            rel, content = next(iter(updates.items()))
            (repo_root / rel).write_bytes(content)
            raise RuntimeError("simulated publish failure")

        with patch("v2.pipeline._publish_metadata", side_effect=partial_publish):
            with self.assertRaises(RuntimeError):
                apply_advance("backslashxx_kernelsu", self.commit, self.root,
                              source_tree=self.tree)
        self.assertEqual(snapshot(self.root), before)

    def test_advance_without_evidence_fails_closed(self):
        with self.assertRaises(ProvenanceError):
            plan_advance("backslashxx_kernelsu", self.commit, self.root)
        rc = main(["--source", "backslashxx_kernelsu", "--commit", self.commit,
                   "--repo-root", str(self.root), "--apply"])
        self.assertEqual(rc, 1)


class TestPlanWhitelist(unittest.TestCase):
    def test_outside_whitelist_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = copy_repo(Path(tmp))
            for rel in (Path(".github/scripts/v2/pipeline.py"),
                        Path(".github/workflows/generate-11-ksu-patch.yml"),
                        Path(".github/fixtures/v2/patch11-policy-commit.txt"),
                        Path("patches/xxksu/11_enable_susfs_for_ksu.patch")):
                with self.subTest(path=str(rel)):
                    with self.assertRaises(ProvenanceError):
                        validate_plan("backslashxx_kernelsu", {rel: b"x"}, root)

    def test_reviewed_revision_change_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = copy_repo(Path(tmp))
            rel = Path("patches/xxksu/BASELINE.json")
            data = json.loads((root / rel).read_text())
            data["policy"]["reviewed_revision"]["resolved_commit"] = "c" * 40
            with self.assertRaises(ProvenanceError):
                validate_plan("backslashxx_kernelsu",
                              {rel: (json.dumps(data, indent=2) + "\n").encode()}, root)


class TestAdvanceSusfs(unittest.TestCase):
    def test_sultan_evidence_advance_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = copy_repo(Path(tmp) / "repo")
            evidence = Path(tmp) / "evidence"
            evidence.mkdir()
            # Retained raw commit object authenticating the new accepted SHA.
            raw = (b"tree " + b"1" * 40 + b"\nauthor t <t@example.com> 1 +0000\n"
                   b"committer t <t@example.com> 1 +0000\n\naccepted\n")
            commit = hashlib.sha1(
                b"commit " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            (evidence / "susfs-source-commit.txt").write_bytes(raw)
            patch_50 = "50_add_susfs_in_gki-android14-6.1.patch"
            fixture = (root / ".github/fixtures/sultan" / patch_50).read_bytes() + b"\n"
            (evidence / patch_50).write_bytes(fixture)
            bundle = load_authoritative_bundle("sultan-android14-6.1", REAL_ROOT)
            (evidence / "fs_susfs.c").write_text(
                bundle.get_file("fs/susfs.c").content, encoding="utf-8")
            (evidence / "include_susfs.h").write_text(
                bundle.get_file("include/linux/susfs.h").content, encoding="utf-8")
            state = json.loads((root / ".github/upstream-state.json").read_text())
            tracked = dict(state["sources"]["authoritative"]["susfs_sultan"]["tracked_files"])
            tracked["kernel_patches/" + patch_50] = (
                "sha256:" + hashlib.sha256(fixture).hexdigest())
            (evidence / "susfs-acceptance.json").write_text(
                json.dumps({"commit": commit, "tracked_files": tracked}, indent=2) + "\n")
            # Candidate bytes identical to production: metadata-only advance.
            public = root / ("patches/sultan-android14-6.1/"
                             "51_deinlined_susfs_hooks_sultan-android14-6.1.patch")
            shutil.copyfile(public, evidence / public.name)

            updates, candidate_state, _ = apply_advance(
                "susfs_sultan", commit, root, evidence_dir=evidence)
            self.assertEqual(candidate_state, "METADATA_ONLY_PROMOTION")
            self.assertTrue(set(updates) <= PLAN_WHITELIST["susfs_sultan"])
            state = json.loads((root / ".github/upstream-state.json").read_text())
            self.assertEqual(
                state["sources"]["authoritative"]["susfs_sultan"]["commit"], commit)
            self.assertEqual(
                (root / ".github/fixtures/sultan" / patch_50).read_bytes(), fixture)
            ok, errors = verify_provenance(root)
            self.assertTrue(ok, errors)


if __name__ == "__main__":
    unittest.main()
