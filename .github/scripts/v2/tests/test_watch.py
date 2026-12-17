"""Focused test suite for Phase 1 upstream watch, classification, and escalation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from v2.adapters.xxksu import PATCH11_CANONICAL_FILES
from v2.watch.checker import (
    PATCH11_DEPENDENCY_FILES,
    UpstreamWatcher,
    compute_composite_hash,
    compute_normalized_patch_hash,
    fetch_remote_commit,
)
from v2.watch.escalation import (
    format_issue_body,
    format_issue_title,
)
from v2.watch.model import (
    SourceResult,
    WatchClassification,
    WatchReport,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
STATE_FILE = REPO_ROOT / ".github" / "upstream-state.json"


def local_checkout(files):
    """Offline stand-in for fetch_git_checkout: a one-commit SuSFS tree."""
    import subprocess
    def checkout(url, commit, dest):
        for rel, text in files.items():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            (dest / rel).write_text(text)
        env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
               "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
               "GIT_AUTHOR_DATE": "@1700000000 +0000", "GIT_COMMITTER_DATE": "@1700000000 +0000"}
        for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "susfs")):
            subprocess.run(["git", *args], cwd=dest, env=env, check=True)
        return dest
    return checkout


class WatchModelTests(unittest.TestCase):
    def test_classification_escalation_contract(self):
        with self.subTest(case='all_classifications_present'):
            expected = {
                "NO_CHANGE",
                "IRRELEVANT_CHANGE",
                "SAFE_REGEN_CANDIDATE",
                "SEMANTIC_DRIFT",
                "ANCHOR_DRIFT",
                "REFERENCE_DRIFT",
                "SOURCE_IDENTITY_ERROR",
            }
            actual = {c.value for c in WatchClassification}
            self.assertEqual(actual, expected)
        with self.subTest(case='escalation_predicate'):
            failing = [
                WatchClassification.SEMANTIC_DRIFT,
                WatchClassification.ANCHOR_DRIFT,
                WatchClassification.REFERENCE_DRIFT,
                WatchClassification.SOURCE_IDENTITY_ERROR,
            ]
            non_failing = [
                WatchClassification.NO_CHANGE,
                WatchClassification.IRRELEVANT_CHANGE,
                WatchClassification.SAFE_REGEN_CANDIDATE,
            ]

            for c in failing:
                res = SourceResult(
                    source_id="test",
                    source_type="authoritative",
                    classification=c,
                    old_identity="1",
                    new_identity="2",
                    old_content_hash="h1",
                    new_content_hash="h2",
                )
                self.assertTrue(res.requires_escalation(), f"Expected escalation for {c}")

            for c in non_failing:
                res = SourceResult(
                    source_id="test",
                    source_type="authoritative",
                    classification=c,
                    old_identity="1",
                    new_identity="2",
                    old_content_hash="h1",
                    new_content_hash="h2",
                )
                self.assertFalse(res.requires_escalation(), f"Expected no escalation for {c}")


    def test_composite_hash_deterministic(self):
        map1 = {"b.c": "sha256:222", "a.c": "sha256:111"}
        map2 = {"a.c": "sha256:111", "b.c": "sha256:222"}
        self.assertEqual(compute_composite_hash(map1), compute_composite_hash(map2))


class WatchStateTests(unittest.TestCase):
    def test_upstream_state_file_valid(self):
        self.assertTrue(STATE_FILE.is_file(), "upstream-state.json must exist")
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(data.get("schema"), "xxksu-susfs-upstream-state/v1")
        sources = data.get("sources", {})

        auth = sources.get("authoritative", {})
        self.assertIn("backslashxx_kernelsu", auth)
        self.assertIn("susfs_sultan", auth)
        self.assertIn("susfs_gki", auth)

        self.assertNotIn("reference", sources)

    def test_patch11_dependency_files_match_tracked_minus_canonical(self):
        # H1 contract: the explicit dependency inventory must stay exactly
        # tracked_files - canonical, so no dependency surface can drift
        # outside the SEMANTIC_DRIFT rule unnoticed.
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        tracked = set(data["sources"]["authoritative"]["backslashxx_kernelsu"]["tracked_files"])
        self.assertEqual(set(PATCH11_DEPENDENCY_FILES), tracked - set(PATCH11_CANONICAL_FILES))
        self.assertFalse(set(PATCH11_DEPENDENCY_FILES) & set(PATCH11_CANONICAL_FILES))
        self.assertEqual(len(PATCH11_DEPENDENCY_FILES), len(set(PATCH11_DEPENDENCY_FILES)))

    @patch("subprocess.run")
    def test_fetch_remote_commit_resolves_exact_ref(self, mock_run):
        # When git ls-remote returns multiple refs including HEAD, exact ref must match
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = (
            "30e66dc3a5c65954de865afd8f44682866887544\tHEAD\n"
            "c254cf2dcdffcfb466b7ac6706f705a339adeaa0\trefs/heads/sultan-shiba-susfs-minimal\n"
        )
        mock_run.return_value = mock_proc

        commit = fetch_remote_commit("https://gitlab.com/simonpunk/susfs4ksu.git", "sultan-shiba-susfs-minimal")
        self.assertEqual(commit, "c254cf2dcdffcfb466b7ac6706f705a339adeaa0")
        # Ensure HEAD was not in candidates passed to git ls-remote
        args = mock_run.call_args[0][0]
        self.assertNotIn("HEAD", args)


class WatchClassificationTests(unittest.TestCase):
    def setUp(self):
        self.watcher = UpstreamWatcher(repo_root=REPO_ROOT, state_path=STATE_FILE)

    def test_dry_run_all_no_change(self):
        report = self.watcher.run_all(fetch_remote=False)
        self.assertEqual(len(report.results), 3)
        for r in report.results:
            self.assertEqual(r.classification, WatchClassification.NO_CHANGE)
        self.assertFalse(report.has_failures)

    @patch("v2.watch.checker.fetch_remote_commit")
    def test_upstream_commit_unchanged_yields_no_change(self, mock_commit):
        mock_commit.return_value = "0b138d6a9cfe4dc163aa05c21b1e6a14ff868230"
        info = {
            "repository": "https://github.com/backslashxx/KernelSU.git",
            "ref": "master",
            "commit": "0b138d6a9cfe4dc163aa05c21b1e6a14ff868230",
            "relevant_content_hash": "sha256:ebb3ae93",
            "tracked_files": {},
        }
        res = self.watcher.check_backslashxx_kernelsu(info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.NO_CHANGE)

    @patch("v2.watch.checker.fetch_remote_commit")
    @patch("v2.watch.checker.fetch_git_files")
    def test_irrelevant_change_when_tracked_files_identical(self, mock_files, mock_commit):
        mock_commit.return_value = "ffffffffffffffffffffffffffffffffffffffff"
        mock_files.return_value = {
            "kernel/Kconfig": "content_kconfig",
        }
        info = {
            "repository": "https://github.com/backslashxx/KernelSU.git",
            "ref": "master",
            "commit": "0b138d6a9cfe4dc163aa05c21b1e6a14ff868230",
            "tracked_files": {
                "kernel/Kconfig": f"sha256:{__import__('hashlib').sha256(b'content_kconfig').hexdigest()}",
            },
        }
        info["relevant_content_hash"] = compute_composite_hash(info["tracked_files"])

        res = self.watcher.check_backslashxx_kernelsu(info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.IRRELEVANT_CHANGE)
        self.assertEqual(res.new_identity, "ffffffffffffffffffffffffffffffffffffffff")

    @patch("v2.watch.checker.fetch_remote_commit")
    @patch("v2.watch.checker.fetch_git_files")
    def test_anchor_drift_detected_when_anchor_missing(self, mock_files, mock_commit):
        mock_commit.return_value = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        # Content with corrupted / missing anchor
        mock_files.return_value = {
            "kernel/Kconfig": "totally corrupted without ksu config entries",
        }
        info = {
            "repository": "https://github.com/backslashxx/KernelSU.git",
            "ref": "master",
            "commit": "0b138d6a9cfe4dc163aa05c21b1e6a14ff868230",
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {
                "kernel/Kconfig": "sha256:different_hash",
            },
        }
        res = self.watcher.check_backslashxx_kernelsu(info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.ANCHOR_DRIFT)
        self.assertTrue(res.requires_escalation())
        self.assertIn("kernel/Kconfig", res.affected_files)

    @patch("v2.watch.checker.fetch_remote_commit", return_value="b" * 40)
    @patch("v2.watch.checker.fetch_git_files")
    def test_dependency_drift_mixed_with_canonical_is_semantic_not_safe(self, mock_files, _commit):
        # H1: any dependency-surface file among affected_files blocks
        # SAFE_REGEN (and therefore dispatch), even alongside canonical drift.
        mock_files.return_value = {
            "kernel/Kconfig": "changed canonical",
            "kernel/kernel_compat.h": "changed dependency",
        }
        info = {
            "repository": "https://github.com/backslashxx/KernelSU.git",
            "ref": "master",
            "commit": "0b138d6a9cfe4dc163aa05c21b1e6a14ff868230",
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {
                "kernel/Kconfig": "sha256:different_hash",
                "kernel/kernel_compat.h": "sha256:different_hash",
            },
        }
        res = self.watcher.check_backslashxx_kernelsu(info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.SEMANTIC_DRIFT)
        self.assertTrue(res.requires_escalation())
        self.assertIsNone(res.candidate_patch)
        self.assertIn("Dependency source review required: kernel/kernel_compat.h", res.details)

    @patch("v2.watch.checker.fetch_remote_commit", return_value="c" * 40)
    @patch("v2.watch.checker.fetch_git_files")
    @patch("v2.watch.checker.evaluate_semantic_gate")
    @patch("v2.watch.checker.create_source_bundle")
    @patch("v2.watch.checker.generate_patch11", return_value="candidate patch")
    @patch("v2.watch.checker.apply_patch_to_bundle")
    def test_canonical_only_drift_can_still_be_safe(self, _apply, _gen, _bundle, mock_gate,
                                                    mock_files, _commit):
        # H1 must not over-block: canonical-only drift that passes the gate
        # and exact application remains SAFE_REGEN_CANDIDATE.
        mock_gate.return_value = MagicMock(passed=True)
        mock_files.return_value = {"kernel/Kconfig": "changed canonical"}
        info = {
            "repository": "https://github.com/backslashxx/KernelSU.git",
            "ref": "master",
            "commit": "0b138d6a9cfe4dc163aa05c21b1e6a14ff868230",
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {"kernel/Kconfig": "sha256:different_hash"},
        }
        res = self.watcher.check_backslashxx_kernelsu(info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.SAFE_REGEN_CANDIDATE, res.details)
        self.assertFalse(res.requires_escalation())
        self.assertEqual(res.candidate_patch, "candidate patch")

    @patch("v2.watch.checker.fetch_url_content")
    def test_reference_drift_when_reference_changes(self, mock_url):
        mock_url.return_value = ("new reference patch content", "sha256:new_ref_hash_1234")
        info = {
            "url": "https://github.com/midori01/KernelSU/commit/xx.patch",
            "sha256": "sha256:old_ref_hash_0000",
            "commit_or_ref": "bc1b8e371d80",
        }
        res = self.watcher.check_reference_source("midori_kernelsu_xx_patch", info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.REFERENCE_DRIFT)
        self.assertEqual(res.source_type, "reference")
        # Reference drift escalates (notification) but yields no candidate patch
        self.assertTrue(res.requires_escalation())
        self.assertIsNone(res.candidate_patch)

    @patch("v2.watch.checker.fetch_url_content")
    def test_reference_rebase_identity_change_with_identical_normalized_patch_is_no_change(self, mock_url):
        old_patch_text = (
            "From bc1b8e371d80fb8dbed5ac10096e39f9cf864d56 Mon Sep 17 00:00:00 2001\n"
            "From: midori01 <lv@lvlv.lv>\n"
            "Date: Mon, 14 Sep 2026 19:50:53 +0900\n"
            "Subject: [PATCH] test patch\n"
            "---\n"
            " file.c | 2 +-\n"
            " 1 file changed, 1 insertion(+), 1 deletion(-)\n"
            "\n"
            "diff --git a/file.c b/file.c\n"
            "index 1234567..89abcdef 100644\n"
            "--- a/file.c\n"
            "+++ b/file.c\n"
            "@@ -1,2 +1,2 @@\n"
            " context\n"
            "-old\n"
            "+new\n"
            "-- \n"
            "2.43.0\n"
        )
        new_patch_text = (
            "From 719d466e7228825f0515a0545f5c708c94a80ac5 Mon Sep 17 00:00:00 2001\n"
            "From: midori01 <lv@lvlv.lv>\n"
            "Date: Mon, 14 Sep 2026 19:50:53 +0900\n"
            "Subject: [PATCH] test patch\n"
            "---\n"
            " file.c | 2 +-\n"
            " 1 file changed, 1 insertion(+), 1 deletion(-)\n"
            "\n"
            "diff --git a/file.c b/file.c\n"
            "index 1234567..89abcdef 100644\n"
            "--- a/file.c\n"
            "+++ b/file.c\n"
            "@@ -1,2 +1,2 @@\n"
            " context\n"
            "-old\n"
            "+new\n"
            "-- \n"
            "2.43.0\n"
        )
        old_raw_hash = f"sha256:{hashlib.sha256(old_patch_text.encode('utf-8')).hexdigest()}"
        new_raw_hash = f"sha256:{hashlib.sha256(new_patch_text.encode('utf-8')).hexdigest()}"
        norm_hash = compute_normalized_patch_hash(old_patch_text)

        mock_url.return_value = (new_patch_text, new_raw_hash)
        info = {
            "url": "https://github.com/midori01/KernelSU/commit/xx.patch",
            "sha256": old_raw_hash,
            "normalized_sha256": norm_hash,
            "commit_or_ref": "bc1b8e371d80",
        }
        res = self.watcher.check_reference_source("midori_kernelsu_xx_patch", info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.NO_CHANGE)
        self.assertEqual(res.source_type, "reference")
        self.assertEqual(res.old_identity, "bc1b8e371d80")
        self.assertEqual(res.new_identity[:12], "719d466e7228")
        self.assertFalse(res.requires_escalation())
        self.assertIn("normalized patch content is unchanged", res.details)

    @patch("v2.watch.checker.fetch_url_content")
    def test_reference_drift_when_normalized_content_changes(self, mock_url):
        old_patch_text = (
            "From bc1b8e371d80fb8dbed5ac10096e39f9cf864d56 Mon Sep 17 00:00:00 2001\n"
            "diff --git a/file.c b/file.c\n"
            "--- a/file.c\n"
            "+++ b/file.c\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
        )
        new_patch_text = (
            "From 719d466e7228825f0515a0545f5c708c94a80ac5 Mon Sep 17 00:00:00 2001\n"
            "diff --git a/file.c b/file.c\n"
            "--- a/file.c\n"
            "+++ b/file.c\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+c\n"
        )
        old_raw_hash = f"sha256:{hashlib.sha256(old_patch_text.encode('utf-8')).hexdigest()}"
        new_raw_hash = f"sha256:{hashlib.sha256(new_patch_text.encode('utf-8')).hexdigest()}"
        norm_hash = compute_normalized_patch_hash(old_patch_text)

        mock_url.return_value = (new_patch_text, new_raw_hash)
        info = {
            "url": "https://github.com/midori01/KernelSU/commit/xx.patch",
            "sha256": old_raw_hash,
            "normalized_sha256": norm_hash,
            "commit_or_ref": "bc1b8e371d80",
        }
        res = self.watcher.check_reference_source("midori_kernelsu_xx_patch", info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.REFERENCE_DRIFT)
        self.assertEqual(res.source_type, "reference")
        self.assertTrue(res.requires_escalation())
        self.assertIn("Reference patch content changed", res.details)

    @patch("v2.watch.checker.fetch_remote_commit")
    def test_source_identity_error_on_network_failure(self, mock_commit):
        mock_commit.side_effect = RuntimeError("Connection timed out")
        info = {
            "repository": "https://github.com/backslashxx/KernelSU.git",
            "ref": "master",
            "commit": "0b138d6a9cfe4dc163aa05c21b1e6a14ff868230",
            "relevant_content_hash": "sha256:hash",
            "tracked_files": {},
        }
        res = self.watcher.check_backslashxx_kernelsu(info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.SOURCE_IDENTITY_ERROR)
        self.assertTrue(res.requires_escalation())
        self.assertIn("Connection timed out", res.details)


class WatchEscalationTests(unittest.TestCase):
    def test_issue_formatting(self):
        result = SourceResult(
            source_id="test_source",
            source_type="authoritative",
            classification=WatchClassification.SEMANTIC_DRIFT,
            old_identity="old_commit_123",
            new_identity="new_commit_456",
            old_content_hash="sha256:old_hash",
            new_content_hash="sha256:new_hash",
            affected_files=("fs/exec.c", "kernel/ksu.c"),
            affected_semantics=("susfs.exec.hook",),
            details="Context line mismatch in hunk #3",
            reproduction_command="PYTHONPATH=.github/scripts python3 -m v2.watch.cli --source test_source",
        )

        title = format_issue_title(result)
        self.assertIn("[AGY-REQUIRED]", title)
        self.assertIn("test_source", title)
        self.assertIn("SEMANTIC_DRIFT", title)

        body = format_issue_body(result)
        self.assertIn("old_commit_123", body)
        self.assertIn("new_commit_456", body)
        self.assertIn("fs/exec.c", body)
        self.assertIn("susfs.exec.hook", body)
        self.assertIn("Context line mismatch", body)
        self.assertIn("PYTHONPATH=.github/scripts python3 -m v2.watch.cli", body)


class SuSFSWatcherRegressionTests(unittest.TestCase):
    def setUp(self):
        self.watcher = UpstreamWatcher(repo_root=REPO_ROOT, state_path=STATE_FILE)

    def test_deinline_target_isolation(self):
        from v2.policy.patch51_source import get_adapter

        gki = get_adapter("gki-android16-6.12-r38-patch51")
        sultan = get_adapter("sultan-android14-6.1-patch51")
        self.assertNotEqual(gki.target_id, sultan.target_id)
        self.assertNotEqual(gki.source_state_key, sultan.source_state_key)
        self.assertNotEqual(gki.commit_fixture_relpath, sultan.commit_fixture_relpath)

        sample_super = (
            '#include "internal.h"\n\n'
            "static void dummy(void) {}\n\n"
            "#ifdef CONFIG_KSU_SUSFS_SUS_MOUNT\n"
            "extern bool susfs_is_current_ksu_domain(void);\n"
            "extern struct static_key_true susfs_is_sdcard_android_data_not_decrypted;\n"
            "#endif // #ifdef CONFIG_KSU_SUSFS_SUS_MOUNT\n\n"
        )
        gki_super = gki.apply_target_adaptation("fs/super.c", sample_super)
        sultan_super = sultan.apply_target_adaptation("fs/super.c", sample_super)
        self.assertEqual(sultan_super, sample_super)
        self.assertLess(
            gki_super.index("extern bool susfs_is_current_ksu_domain"),
            gki_super.index("static void dummy"),
        )

    @patch("v2.watch.checker.fetch_remote_commit")
    @patch("v2.watch.checker.fetch_git_files")
    def test_susfs_drift_detected_on_unbundled_file(self, mock_files, mock_commit):
        mock_commit.return_value = "new_sultan_commit_c254cf2d"
        new_patch = """diff --git a/fs/dcache.c b/fs/dcache.c
--- a/fs/dcache.c
+++ b/fs/dcache.c
@@ -10,1 +10,2 @@
 int a;
+int b;
"""
        mock_files.return_value = {
            "kernel_patches/50_add_susfs_in_gki-android14-6.1.patch": new_patch,
        }
        info = {
            "repository": "https://gitlab.com/simonpunk/susfs4ksu.git",
            "ref": "sultan-shiba-susfs-minimal",
            "commit": "old_commit_7fd1da8e",
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {
                "kernel_patches/50_add_susfs_in_gki-android14-6.1.patch": "sha256:different",
            },
        }
        with patch("v2.watch.checker.fetch_git_checkout", local_checkout(mock_files.return_value)):
            res = self.watcher.check_susfs_authoritative("susfs_sultan", "sultan-android14-6.1", info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.SEMANTIC_DRIFT)
        self.assertTrue(res.requires_escalation())
        self.assertIn("unreviewed files in Patch 50", res.details)
        self.assertIn("fs/dcache.c", res.details)

    @patch("v2.watch.checker.fetch_remote_commit")
    @patch("v2.watch.checker.fetch_git_files")
    def test_susfs_drift_when_candidate_fails_strict_apply(self, mock_files, mock_commit):
        mock_commit.return_value = "new_gki_commit_2528bdb0"
        # Context mismatch on existing bundled file
        new_patch = """diff --git a/fs/stat.c b/fs/stat.c
--- a/fs/stat.c
+++ b/fs/stat.c
@@ -9999,1 +9999,2 @@
 completely_nonexistent_context_line();
+int injected_var;
"""
        mock_files.return_value = {
            "kernel_patches/50_add_susfs_in_gki-android16-6.12.patch": new_patch,
        }
        info = {
            "repository": "https://gitlab.com/simonpunk/susfs4ksu.git",
            "ref": "gki-android16-6.12",
            "commit": "old_commit_c8f64e41",
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {
                "kernel_patches/50_add_susfs_in_gki-android16-6.12.patch": "sha256:different",
            },
        }
        with patch("v2.watch.checker.fetch_git_checkout", local_checkout(mock_files.return_value)):
            res = self.watcher.check_susfs_authoritative("susfs_gki", "gki-android16-6.12", info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.SEMANTIC_DRIFT)
        self.assertTrue(res.requires_escalation())
        self.assertIn("Candidate Patch 51 generation failed", res.details)

    def test_pipeline_failure_comments_on_open_issue_else_creates(self):
        from v2.watch.escalation import report_pipeline_failure
        title = "[AGY-REQUIRED] Production pipeline failed: 11 Patch"
        open_issue = [{"number": 7, "title": title, "url": "u7"},
                      {"number": 8, "title": "[AGY-REQUIRED] Upstream Drift: susfs_gki (X)", "url": "u8"}]
        with patch("v2.watch.escalation.subprocess.run",
                   return_value=MagicMock(stdout=json.dumps(open_issue))) as run:
            self.assertEqual(report_pipeline_failure("11 Patch", "run-url", "o/r"), "u7")
            self.assertEqual(run.call_args.args[0][:4], ["gh", "issue", "comment", "7"])
        with patch("v2.watch.escalation.subprocess.run",
                   side_effect=[MagicMock(stdout="[]"), MagicMock(stdout="new-url\n")]) as run:
            self.assertEqual(report_pipeline_failure("11 Patch", "run-url", "o/r"), "new-url")
            create = run.call_args.args[0]
            self.assertEqual(create[:3], ["gh", "issue", "create"])
            self.assertEqual(create[create.index("--title") + 1], title)
            self.assertIn("run-url", create[create.index("--body") + 1])

    def test_current_content_closes_only_that_sources_escalations(self):
        from v2.watch.escalation import close_resolved_issues
        issues = [{"number": 19, "title": "[AGY-REQUIRED] Upstream Drift: susfs_sultan (SEMANTIC_DRIFT)"},
                  {"number": 20, "title": "[AGY-REQUIRED] Upstream Drift: susfs_gki (SEMANTIC_DRIFT)"}]
        def result(classification):
            return SourceResult(source_id="susfs_sultan", source_type="authoritative",
                                classification=classification, old_identity="a" * 40, new_identity="a" * 40,
                                old_content_hash="h", new_content_hash="h", details="")
        with patch("v2.watch.escalation.shutil.which", return_value="gh"), \
             patch("v2.watch.escalation.subprocess.run",
                   return_value=MagicMock(stdout=json.dumps(issues))) as run:
            self.assertEqual(close_resolved_issues(result(WatchClassification.NO_CHANGE)), [19])
            self.assertEqual(run.call_args.args[0][:4], ["gh", "issue", "close", "19"])
            self.assertEqual(close_resolved_issues(result(WatchClassification.IRRELEVANT_CHANGE)), [19])
            self.assertEqual(close_resolved_issues(result(WatchClassification.SEMANTIC_DRIFT)), [])

    @patch("v2.watch.checker.fetch_remote_commit", return_value="f" * 40)
    def test_susfs_core_only_revision_is_safe_with_production_generator(self, _):
        p50 = "kernel_patches/50_add_susfs_in_gki-android14-6.1.patch"
        old = {p50: (REPO_ROOT / ".github/fixtures/sultan" / Path(p50).name).read_text(),
               "kernel_patches/fs/susfs.c": "old core\n"}
        new = {**old, "kernel_patches/fs/susfs.c": "new core\n"}
        info = json.loads(STATE_FILE.read_text())["sources"]["authoritative"]["susfs_sultan"]
        info["tracked_files"] = {p: "sha256:" + hashlib.sha256(v.encode()).hexdigest() for p, v in old.items()}
        info["relevant_content_hash"] = compute_composite_hash(info["tracked_files"])
        def fetch(url, commit, paths):
            values = old if commit == info["commit"] else new
            return {p: values[p] for p in paths}
        with patch("v2.watch.checker.fetch_git_files", side_effect=fetch), \
             patch("v2.watch.checker.fetch_git_checkout", local_checkout(new)):
            res = self.watcher.check_susfs_authoritative("susfs_sultan", "sultan-android14-6.1", info)
        self.assertEqual(res.classification, WatchClassification.SAFE_REGEN_CANDIDATE, res.details)
        self.assertIn("Date: Tue, 14 Nov 2023 22:13:20 +0000", res.candidate_patch)

    @patch("v2.watch.checker.fetch_remote_commit", return_value="f" * 40)
    def test_susfs_gate_advisory_downgrades_to_semantic_drift_and_skips_dispatch(self, _):
        # Patch 10 lineage drift is a gate advisory for Patch 51 (gate passes);
        # the watcher must not auto-dispatch it as SAFE_REGEN_CANDIDATE.
        p50 = "kernel_patches/50_add_susfs_in_gki-android16-6.12.patch"
        p10 = "kernel_patches/KernelSU/10_enable_susfs_for_ksu.patch"
        accepted_50 = (REPO_ROOT / ".github/fixtures/r38" / Path(p50).name).read_text()
        diff = ("diff --git a/kernel/lineage.c b/kernel/lineage.c\n--- a/kernel/lineage.c\n"
                "+++ b/kernel/lineage.c\n@@ -1,1 +1,2 @@\n int a;\n+{}\n")
        old = {p50: accepted_50, p10: diff.format("int b;")}
        new = {p50: accepted_50, p10: diff.format("unreviewed_lineage_call();")}
        info = {
            "repository": "https://gitlab.com/simonpunk/susfs4ksu.git",
            "ref": "gki-android16-6.12",
            "commit": "a" * 40,
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {p: "sha256:" + hashlib.sha256(v.encode()).hexdigest()
                              for p, v in old.items()},
        }
        def fetch(url, commit, paths):
            values = old if commit == info["commit"] else new
            return {p: values[p] for p in paths}
        with patch("v2.watch.checker.fetch_git_files", side_effect=fetch), \
             patch("v2.watch.checker.fetch_git_checkout") as checkout:
            res = self.watcher.check_susfs_authoritative("susfs_gki", "gki-android16-6.12", info)
        self.assertEqual(res.classification, WatchClassification.SEMANTIC_DRIFT, res.details)
        self.assertTrue(res.requires_escalation())
        self.assertIsNone(res.candidate_patch)
        checkout.assert_not_called()
        self.assertIn("Patch 10 lineage drift: 1 new UNKNOWN", res.details)
        self.assertIn("Patch 10 lineage drift: 1 new UNKNOWN", format_issue_body(res))
        # CLI: advisory result enters escalation, never dispatch_plan.
        from v2.watch.cli import main
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cand_dir = Path(td) / "candidate_patches"
            report = WatchReport(results=(res,), timestamp="2026-12-17T00:00:00Z")
            with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=report), \
                 patch("v2.watch.cli.escalate_issue", return_value="https://example.invalid/1") as escalate:
                ret = main(["--dry-run", "--source", "susfs_gki", "--escalate", "--candidate-dir", str(cand_dir), "--no-dashboard"])
            self.assertEqual(ret, 0)
            self.assertFalse((cand_dir / "dispatch.json").exists())
            escalate.assert_called_once()
            self.assertIn("Patch 10 lineage drift", escalate.call_args.args[0].details)

    @patch("v2.watch.checker.fetch_remote_commit")
    @patch("v2.watch.checker.fetch_git_files")
    @patch("v2.watch.checker.apply_patch_to_bundle")
    def test_susfs_drift_detected_on_unknown_semantic_unit(self, mock_apply, mock_files, mock_commit):
        mock_commit.return_value = "new_gki_commit_2528bdb0"
        mock_apply.return_value = None

        old_patch = """diff --git a/fs/statfs.c b/fs/statfs.c
--- a/fs/statfs.c
+++ b/fs/statfs.c
@@ -10,1 +10,2 @@
 int flags;
+int old_flags;
"""
        new_patch = """diff --git a/fs/statfs.c b/fs/statfs.c
--- a/fs/statfs.c
+++ b/fs/statfs.c
@@ -10,1 +10,3 @@
 int flags;
+int old_flags;
+int totally_new_unmodeled_susfs_hook(void);
"""
        def mock_fetch(repo_url, commit, paths):
            if commit == "old_commit_c8f64e41":
                return {"kernel_patches/50_add_susfs_in_gki-android16-6.12.patch": old_patch}
            return {"kernel_patches/50_add_susfs_in_gki-android16-6.12.patch": new_patch}

        mock_files.side_effect = mock_fetch

        info = {
            "repository": "https://gitlab.com/simonpunk/susfs4ksu.git",
            "ref": "gki-android16-6.12",
            "commit": "old_commit_c8f64e41",
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {
                "kernel_patches/50_add_susfs_in_gki-android16-6.12.patch": "sha256:different",
            },
        }
        res = self.watcher.check_susfs_authoritative("susfs_gki", "gki-android16-6.12", info, fetch_remote=True)
        self.assertEqual(res.classification, WatchClassification.SEMANTIC_DRIFT)
        self.assertTrue(res.requires_escalation())
        self.assertIn("UNKNOWN semantic units", res.details)

    @patch("v2.watch.checker.fetch_remote_commit", return_value="new_gki_commit_2528bdb0")
    @patch("v2.watch.checker.fetch_git_files")
    def test_susfs_baseline_fetch_failure_fails_closed_without_dispatch(self, mock_files, _mock_commit):
        # H3: accepted Patch 50/10 baseline fetch failure must not degrade to
        # a fixture/empty comparison that can still classify SAFE.
        import tempfile
        from v2.watch import cli

        p50 = "kernel_patches/50_add_susfs_in_gki-android16-6.12.patch"
        p10 = "kernel_patches/KernelSU/10_enable_susfs_for_ksu.patch"
        new_contents = {p50: "new patch 50\n", p10: "new patch 10\n"}
        info = {
            "repository": "https://gitlab.com/simonpunk/susfs4ksu.git",
            "ref": "gki-android16-6.12",
            "commit": "old_commit_c8f64e41",
            "relevant_content_hash": "sha256:old_hash",
            "tracked_files": {p50: "sha256:different", p10: "sha256:different"},
        }

        def fetch_or_fail(repo_url, commit, paths):
            if commit == info["commit"]:
                raise FileNotFoundError(
                    f"Missing required tracked files at {commit}: {p10}")
            return {p: new_contents[p] for p in paths}

        for side_effect in (fetch_or_fail,
                            lambda url, commit, paths: (
                                {p50: "old patch 50\n"} if commit == info["commit"]
                                else {p: new_contents[p] for p in paths})):
            with self.subTest(side_effect=side_effect):
                mock_files.side_effect = side_effect
                res = self.watcher.check_susfs_authoritative(
                    "susfs_gki", "gki-android16-6.12", info, fetch_remote=True)
                self.assertEqual(res.classification, WatchClassification.SOURCE_IDENTITY_ERROR)
                self.assertTrue(res.requires_escalation())
                self.assertIsNone(res.candidate_patch)
                self.assertIn("susfs_gki", res.details)
                self.assertIn(p50, res.details)
                self.assertIn(p10, res.details)
                self.assertIn(info["commit"], res.details)

                # The CLI dispatches production only for SAFE_REGEN_CANDIDATE:
                # this result must produce no dispatch plan.
                report = WatchReport(results=(res,), timestamp="2026-12-17T00:00:00Z")
                with tempfile.TemporaryDirectory() as td, \
                        patch.object(cli.UpstreamWatcher, "run_all", return_value=report), \
                        patch("v2.manifests.patch_manifest.verify_patch_manifest",
                              return_value=(True, [])):
                    rc = cli.main(["--dry-run", "--source", "susfs_gki",
                                   "--state-file", str(STATE_FILE),
                                   "--repo-root", str(REPO_ROOT),
                                   "--candidate-dir", td,
                                   "--no-dashboard", "--json"])
                    self.assertEqual(rc, 0)
                    self.assertFalse((Path(td) / "dispatch.json").exists())


class XxksuDependencyRewriteTests(unittest.TestCase):
    def test_dependency_only_orphan_revision_enters_review_and_becomes_current(self):
        import subprocess
        import tempfile
        from v2.source.baseline import load_authoritative_bundle

        state = json.loads(STATE_FILE.read_text())
        accepted = state["sources"]["authoritative"]["backslashxx_kernelsu"]
        dependencies = {"kernel/hook/lsm_hooks_list.c", "kernel/kernel_compat.h",
                        "kernel/kernel_includes.h"}
        self.assertTrue(dependencies <= accepted["tracked_files"].keys())
        self.assertFalse(dependencies & set(PATCH11_CANONICAL_FILES))
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=tree, text=True,
                                               stderr=subprocess.DEVNULL).strip()
            git("init", "-b", "accepted")
            files = {entry.path: entry.content for entry in load_authoritative_bundle("xxksu", REPO_ROOT).files}
            files.update({path: "/* dependency before review */\n" for path in dependencies})
            for path, content in files.items():
                dest = tree / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content)
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "--no-gpg-sign", "-m", "accepted source")
            old = git("rev-parse", "HEAD")
            info = {**accepted, "repository": str(tree), "commit": old,
                    "tracked_files": {path: "sha256:" + hashlib.sha256(content.encode()).hexdigest()
                                      for path, content in files.items()}}
            info["relevant_content_hash"] = compute_composite_hash(info["tracked_files"])
            git("checkout", "--orphan", accepted["ref"])
            dependency = "kernel/kernel_compat.h"
            (tree / dependency).write_text("/* dependency changed; source review required */\n")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "--no-gpg-sign", "-m", "rewritten source")
            new = git("rev-parse", "HEAD")
            self.assertEqual(subprocess.run(["git", "merge-base", "--is-ancestor", old, new],
                                           cwd=tree).returncode, 1)
            watcher = UpstreamWatcher(REPO_ROOT, STATE_FILE)
            result = watcher.check_backslashxx_kernelsu(info)
            # H1: dependency-only drift enters source review as
            # SEMANTIC_DRIFT (escalation, no candidate, no dispatch);
            # it must not classify SAFE_REGEN_CANDIDATE.
            self.assertEqual(result.classification, WatchClassification.SEMANTIC_DRIFT, result.details)
            self.assertTrue(result.requires_escalation())
            self.assertIsNone(result.candidate_patch)
            self.assertEqual((result.old_identity, result.new_identity), (old, new))
            self.assertEqual(result.affected_files, (dependency,))
            self.assertIn("Dependency source review required: " + dependency, result.details)
            info["commit"] = new  # simulated acceptance; next comparison uses B
            info["tracked_files"][dependency] = "sha256:" + hashlib.sha256((tree / dependency).read_bytes()).hexdigest()
            info["relevant_content_hash"] = compute_composite_hash(info["tracked_files"])
            current = watcher.check_backslashxx_kernelsu(info)
            self.assertEqual(current.classification, WatchClassification.NO_CHANGE)
            self.assertEqual((current.old_identity, current.new_identity), (new, new))

    def test_cli_dispatch_plan_generation(self):
        from v2.watch.cli import main
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cand_dir = Path(td) / "candidate_patches"
            ret = main(["--dry-run", "--candidate-dir", str(cand_dir), "--no-dashboard"])
            self.assertEqual(ret, 0)
            self.assertFalse((cand_dir / "dispatch.json").exists())

    def test_cli_dispatch_plan_with_safe_candidate(self):
        from v2.watch.cli import main
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cand_dir = Path(td) / "candidate_patches"
            mock_res = SourceResult(
                source_id="backslashxx_kernelsu",
                source_type="authoritative",
                classification=WatchClassification.SAFE_REGEN_CANDIDATE,
                old_identity="1111111111111111111111111111111111111111",
                new_identity="2222222222222222222222222222222222222222",
                old_content_hash="sha256:0000",
                new_content_hash="sha256:1111",
                candidate_patch="diff --git a/a b/a\n",
                candidate_patch_name="11_enable_susfs_for_ksu.patch",
            )
            mock_report = WatchReport(results=(mock_res,), timestamp="2026-10-14T00:00:00Z")
            with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=mock_report):
                ret = main(["--dry-run", "--source", "backslashxx_kernelsu", "--candidate-dir", str(cand_dir), "--no-dashboard"])
                self.assertEqual(ret, 0)
                dispatch_file = cand_dir / "dispatch.json"
                self.assertTrue(dispatch_file.exists())
                data = json.loads(dispatch_file.read_text(encoding="utf-8"))
                self.assertTrue(data["dispatch_11"])
                self.assertEqual(data["ksu_commit"], "2222222222222222222222222222222222222222")
                self.assertFalse(data["dispatch_51"])

    def test_escalate_issue_avoids_substring_title_collision(self):
        from v2.watch.escalation import escalate_issue
        issues = [{"number": 99, "title": "[AGY-REQUIRED] Upstream Drift: susfs_gki_v2 (SEMANTIC_DRIFT)",
                   "url": "https://github.com/yapixel/xxksu_susfs_patch/issues/99"}]
        res = SourceResult(
            source_id="susfs_gki",
            source_type="authoritative",
            classification=WatchClassification.SEMANTIC_DRIFT,
            old_identity="a" * 40,
            new_identity="b" * 40,
            old_content_hash="h1",
            new_content_hash="h2",
            details="drift",
        )
        with patch("v2.watch.escalation.shutil.which", return_value="gh"), \
             patch("v2.watch.escalation.subprocess.run", side_effect=[
                 MagicMock(stdout=json.dumps(issues)),
                 MagicMock(stdout="https://github.com/yapixel/xxksu_susfs_patch/issues/100\n"),
             ]) as run:
            url = escalate_issue(res)
        self.assertEqual(url, "https://github.com/yapixel/xxksu_susfs_patch/issues/100")
        self.assertEqual(run.call_args_list[1].args[0][:3], ["gh", "issue", "create"])

    def test_cli_returns_nonzero_when_escalation_fails(self):
        from v2.watch.cli import main
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cand_dir = Path(td) / "candidate_patches"
            mock_res = SourceResult(
                source_id="susfs_gki",
                source_type="authoritative",
                classification=WatchClassification.SEMANTIC_DRIFT,
                old_identity="1" * 40,
                new_identity="2" * 40,
                old_content_hash="sha256:0000",
                new_content_hash="sha256:1111",
                details="semantic drift",
            )
            mock_report = WatchReport(results=(mock_res,), timestamp="2026-10-14T00:00:00Z")
            with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=mock_report), \
                 patch("v2.watch.cli.escalate_issue", return_value=None):
                ret = main(["--dry-run", "--source", "susfs_gki", "--escalate", "--candidate-dir", str(cand_dir), "--no-dashboard"])
            self.assertEqual(ret, 1)



class DispatchCandidateShaTests(unittest.TestCase):
    """P1: dispatch.json carries watcher precheck candidate SHA-256."""

    def _result(self, source_id, sha=None, patch_text=None):
        return SourceResult(
            source_id=source_id, source_type="authoritative",
            classification=WatchClassification.SAFE_REGEN_CANDIDATE,
            old_identity="1" * 40, new_identity="2" * 40,
            old_content_hash="sha256:0000", new_content_hash="sha256:1111",
            candidate_patch=patch_text, candidate_patch_name="x.patch",
            candidate_sha256=sha,
        )

    def test_dispatch_plan_carries_candidate_shas(self):
        from v2.watch.cli import build_dispatch_plan
        sha11, sha_s, sha_g = "a" * 64, "b" * 64, "c" * 64
        report = WatchReport(results=(
            self._result("backslashxx_kernelsu", sha11),
            self._result("susfs_sultan", sha_s),
            self._result("susfs_gki", sha_g),
        ), timestamp="2026-12-17T00:00:00Z")
        plan = build_dispatch_plan(report)
        self.assertTrue(plan["dispatch_11"])
        self.assertEqual(plan["expected_candidate_sha256"], sha11)
        self.assertTrue(plan["dispatch_51"])
        self.assertEqual(plan["expected_sultan_candidate_sha256"], sha_s)
        self.assertEqual(plan["expected_gki_candidate_sha256"], sha_g)

    def test_dispatch_plan_falls_back_to_candidate_bytes(self):
        from v2.watch.cli import build_dispatch_plan
        text = "diff --git a/a b/a\n"
        report = WatchReport(results=(self._result("backslashxx_kernelsu", None, text),),
                               timestamp="2026-12-17T00:00:00Z")
        plan = build_dispatch_plan(report)
        self.assertEqual(plan["expected_candidate_sha256"],
                         hashlib.sha256(text.encode("utf-8")).hexdigest())
        self.assertIsNone(plan["expected_sultan_candidate_sha256"])



class DispatchGuardTests(unittest.TestCase):
    """P2: blocked_commits, idempotency key, duplicate suppression, circuit."""

    def _safe(self, source_id="backslashxx_kernelsu"):
        return SourceResult(
            source_id=source_id, source_type="authoritative",
            classification=WatchClassification.SAFE_REGEN_CANDIDATE,
            old_identity="1" * 40, new_identity="2" * 40,
            old_content_hash="sha256:0000", new_content_hash="sha256:1111",
            candidate_patch="diff --git a/a b/a\n",
            candidate_patch_name="11_enable_susfs_for_ksu.patch")

    def test_idempotency_key_stable_and_sensitive(self):
        from v2.watch.checker import candidate_sha256, idempotency_key
        cand = candidate_sha256("diff --git a/a b/a\n")
        key = idempotency_key("backslashxx_kernelsu", "1" * 40, "2" * 40, cand)
        self.assertEqual(key, idempotency_key("backslashxx_kernelsu", "1" * 40, "2" * 40, cand))
        self.assertEqual(key, hashlib.sha256(
            "\0".join(["backslashxx_kernelsu", "1" * 40, "2" * 40, cand]).encode()).hexdigest())
        self.assertNotEqual(key, idempotency_key("susfs_gki", "1" * 40, "2" * 40, cand))
        self.assertNotEqual(key, idempotency_key("backslashxx_kernelsu", "1" * 40, "3" * 40, cand))
        self.assertNotEqual(key, idempotency_key("backslashxx_kernelsu", "1" * 40, "2" * 40))
        self.assertEqual(idempotency_key("s", "a", "b", "sha256:" + cand),
                         idempotency_key("s", "a", "b", cand))

    def test_old_state_without_guard_fields_is_compatible(self):
        from v2.watch.checker import blocked_commits, circuit_open, dispatch_ledger
        self.assertEqual(blocked_commits({}), ())
        self.assertEqual(blocked_commits({"blocked_commits": "nope"}), ())
        self.assertEqual(dispatch_ledger({}), ())
        self.assertEqual(dispatch_ledger({"dispatch_ledger": [{"x": 1}, "junk"]}), ({"x": 1},))
        self.assertFalse(circuit_open((), "k"))
        # Shipped state carries the optional fields empty; schema unchanged.
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(data["dispatch_ledger"], [])
        for info in data["sources"]["authoritative"].values():
            self.assertEqual(info["blocked_commits"], [])

    @patch("v2.watch.checker.fetch_git_files")
    @patch("v2.watch.checker.fetch_remote_commit", return_value="2" * 40)
    def test_blocked_commit_escalates_without_fetch_or_dispatch(self, _commit, mock_files):
        watcher = UpstreamWatcher(repo_root=REPO_ROOT, state_path=STATE_FILE)
        info = {"repository": "https://example.invalid/r.git", "ref": "main",
                "commit": "1" * 40, "relevant_content_hash": "sha256:0000",
                "tracked_files": {"kernel/ksu.c": "sha256:1111"},
                "blocked_commits": ["2" * 40]}
        for check in (lambda: watcher.check_backslashxx_kernelsu(info),
                      lambda: watcher.check_susfs_authoritative(
                          "susfs_gki", "gki-android16-6.12", info)):
            res = check()
            self.assertEqual(res.classification, WatchClassification.SEMANTIC_DRIFT)
            self.assertTrue(res.requires_escalation())
            self.assertIn("blocked_commits", res.details)
        mock_files.assert_not_called()

    def test_duplicate_suppression_window(self):
        import datetime
        from v2.watch.checker import duplicate_dispatch_suppressed
        now = datetime.datetime(2026, 12, 17, 12, 0, tzinfo=datetime.timezone.utc)
        key = "ab" * 32
        def run(hours_ago, conclusion="failure", title=None):
            ts = (now - datetime.timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
            return {"createdAt": ts, "status": "completed", "conclusion": conclusion,
                    "displayTitle": title if title is not None else f"dispatch {key}"}
        self.assertTrue(duplicate_dispatch_suppressed([run(1)], key, now=now))
        self.assertTrue(duplicate_dispatch_suppressed([run(47)], key, now=now))
        self.assertFalse(duplicate_dispatch_suppressed([run(49)], key, now=now))
        self.assertFalse(duplicate_dispatch_suppressed([run(1, "cancelled")], key, now=now))
        self.assertFalse(duplicate_dispatch_suppressed([run(1, title="no key here")], key, now=now))
        self.assertFalse(duplicate_dispatch_suppressed(
            [{"createdAt": "junk", "status": "completed", "conclusion": "failure",
              "displayTitle": key}], key, now=now))

    def test_circuit_breaker_counts_and_cli_suppression(self):
        from v2.watch.checker import circuit_open, dispatch_failure_count
        from v2.watch.cli import apply_circuit_breaker, build_dispatch_plan, main, result_idempotency_key
        import tempfile
        res = self._safe()
        key = result_idempotency_key(res)
        one = [{"idempotency_key": key, "result": "failure"}]
        two = one + [{"idempotency_key": key, "result": "failure"},
                     {"idempotency_key": key, "result": "dispatched"},
                     {"idempotency_key": "other", "result": "failure"}]
        self.assertEqual(dispatch_failure_count(two, key), 2)
        self.assertFalse(circuit_open(one, key))
        self.assertTrue(circuit_open(two, key))
        self.assertEqual(apply_circuit_breaker((res,), one)[0].classification,
                         WatchClassification.SAFE_REGEN_CANDIDATE)
        guarded = apply_circuit_breaker((res,), two)[0]
        self.assertEqual(guarded.classification, WatchClassification.SEMANTIC_DRIFT)
        self.assertTrue(guarded.requires_escalation())
        self.assertIsNone(guarded.candidate_patch)
        # End to end: ledger with 2 failures in state -> no dispatch.json.
        report = WatchReport(results=(res,), timestamp="2026-12-17T00:00:00+00:00")
        plan = build_dispatch_plan(report)
        self.assertEqual(plan["idempotency_keys"], {"backslashxx_kernelsu": key})
        self.assertEqual(plan["dispatches"][0]["workflow"], "generate-11-ksu-patch.yml")
        self.assertEqual(plan["ledger_entries"][0]["result"], "dispatched")
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            state.write_text(json.dumps({"sources": {"authoritative": {}},
                                         "dispatch_ledger": two}))
            cand = Path(td) / "candidate_patches"
            with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=report):
                self.assertEqual(main(["--dry-run", "--source", "backslashxx_kernelsu",
                                       "--state-file", str(state), "--candidate-dir",
                                       str(cand), "--no-dashboard"]), 0)
            self.assertFalse((cand / "dispatch.json").exists())

    def test_irrelevant_change_never_dispatches_by_default_d4(self):
        from v2.watch.cli import build_dispatch_plan, irrelevant_advance_enabled
        self.assertFalse(irrelevant_advance_enabled({}))
        res = SourceResult(source_id="susfs_gki", source_type="authoritative",
                           classification=WatchClassification.IRRELEVANT_CHANGE,
                           old_identity="1" * 40, new_identity="2" * 40,
                           old_content_hash="sha256:0000", new_content_hash="sha256:0000")
        plan = build_dispatch_plan(WatchReport(results=(res,), timestamp="t"))
        self.assertFalse(plan["dispatch_11"] or plan["dispatch_51"])
        self.assertEqual(plan["irrelevant_changes"], ["susfs_gki"])
        self.assertFalse(plan["irrelevant_advance_enabled"])

    def test_dashboard_renders_guards_only_when_present(self):
        from v2.watch.dashboard import render_dashboard_body, render_source_identity
        import shutil, tempfile
        res = self._safe()
        self.assertNotIn("Blocked commits", render_source_identity(res, {}))
        info = {"repository": "https://github.com/RexxSU/KernelSU.git", "ref": "rebase",
                "blocked_commits": ["2" * 40]}
        self.assertIn("Blocked commits", render_source_identity(res, info))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".github").mkdir()
            (root / "patches").mkdir()
            shutil.copyfile(REPO_ROOT / "patches/manifest.json", root / "patches/manifest.json")
            state = {"sources": {"authoritative": {"backslashxx_kernelsu": info}},
                     "dispatch_ledger": [{"idempotency_key": "ab" * 32, "result": "failure"}] * 2}
            (root / ".github/upstream-state.json").write_text(json.dumps(state))
            body = render_dashboard_body(
                WatchReport(results=(res,), timestamp="2026-12-17T00:00:00+00:00"),
                repo_root=root, revision="abc1234", branch="main")
            self.assertIn("Dispatch Guards", body)
            self.assertIn("circuit open", body)
            # Old state without guard fields: no guard section.
            state.pop("dispatch_ledger")
            info.pop("blocked_commits")
            (root / ".github/upstream-state.json").write_text(json.dumps(state))
            body = render_dashboard_body(
                WatchReport(results=(res,), timestamp="2026-12-17T00:00:00+00:00"),
                repo_root=root, revision="abc1234", branch="main")
            self.assertNotIn("Dispatch Guards", body)


if __name__ == "__main__":
    unittest.main()


class WatchObservabilityTests(unittest.TestCase):
    """P4: REFERENCE_DRIFT escalation, exit codes, run_all assertion, accepted probe."""

    @staticmethod
    def _result(source_id, classification, source_type="authoritative"):
        return SourceResult(
            source_id=source_id, source_type=source_type, classification=classification,
            old_identity="1" * 40, new_identity="2" * 40,
            old_content_hash="sha256:0000", new_content_hash="sha256:1111",
            details="drift",
        )

    def test_validate_authoritative_results(self):
        from v2.watch.cli import validate_authoritative_results
        full = WatchReport(results=tuple(
            self._result(sid, WatchClassification.NO_CHANGE)
            for sid in ("backslashxx_kernelsu", "susfs_sultan", "susfs_gki")),
            timestamp="2026-10-14T00:00:00Z")
        validate_authoritative_results(full)
        validate_authoritative_results(
            WatchReport(results=full.results[:1], timestamp=full.timestamp),
            source_filter="backslashxx_kernelsu")
        # Missing authoritative source in a full run is an anomaly, not health.
        with self.assertRaises(RuntimeError):
            validate_authoritative_results(
                WatchReport(results=full.results[:2], timestamp=full.timestamp))
        with self.assertRaises(RuntimeError):
            validate_authoritative_results(full, source_filter="susfs_gki")
        with self.assertRaises(RuntimeError):
            validate_authoritative_results(
                WatchReport(results=(), timestamp=full.timestamp), source_filter="nope")
        # Reference filter: no authoritative result, exactly that reference.
        validate_authoritative_results(
            WatchReport(results=(self._result("ref", WatchClassification.NO_CHANGE, "reference"),),
                        timestamp=full.timestamp),
            source_filter="ref")

    def test_cli_fail_on_drift_exit_codes(self):
        from v2.watch.cli import main
        import tempfile
        for classification in (WatchClassification.SEMANTIC_DRIFT,
                               WatchClassification.ANCHOR_DRIFT,
                               WatchClassification.REFERENCE_DRIFT,
                               WatchClassification.SOURCE_IDENTITY_ERROR):
            with self.subTest(classification=classification), tempfile.TemporaryDirectory() as td:
                report = WatchReport(
                    results=(self._result("susfs_gki", classification),),
                    timestamp="2026-10-14T00:00:00Z")
                with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=report):
                    ret = main(["--dry-run", "--source", "susfs_gki", "--fail-on-drift",
                                "--candidate-dir", td, "--no-dashboard"])
                self.assertEqual(ret, 1)
                # Without --fail-on-drift (production dashboard-sync call) drift stays green.
                with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=report):
                    ret = main(["--dry-run", "--source", "susfs_gki",
                                "--candidate-dir", td, "--no-dashboard"])
                self.assertEqual(ret, 0)
        with tempfile.TemporaryDirectory() as td:
            report = WatchReport(
                results=(self._result("susfs_gki", WatchClassification.NO_CHANGE),),
                timestamp="2026-10-14T00:00:00Z")
            with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=report):
                ret = main(["--dry-run", "--source", "susfs_gki", "--fail-on-drift",
                            "--candidate-dir", td, "--no-dashboard"])
            self.assertEqual(ret, 0)

    def test_cli_dispatch_written_despite_reference_drift_failure(self):
        # Safe candidate + REFERENCE_DRIFT: exit non-zero, dispatch.json still
        # written so the always() dispatch step can proceed.
        from v2.watch.cli import main
        import tempfile
        safe = SourceResult(
            source_id="backslashxx_kernelsu", source_type="authoritative",
            classification=WatchClassification.SAFE_REGEN_CANDIDATE,
            old_identity="1" * 40, new_identity="2" * 40,
            old_content_hash="sha256:0000", new_content_hash="sha256:1111",
            candidate_patch="diff --git a/a b/a\n",
            candidate_patch_name="11_enable_susfs_for_ksu.patch")
        report = WatchReport(results=(
            safe,
            self._result("susfs_sultan", WatchClassification.NO_CHANGE),
            self._result("susfs_gki", WatchClassification.NO_CHANGE),
            self._result("ref", WatchClassification.REFERENCE_DRIFT, "reference"),
        ), timestamp="2026-10-14T00:00:00Z")
        with tempfile.TemporaryDirectory() as td:
            cand_dir = Path(td) / "candidate_patches"
            with patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=report):
                ret = main(["--dry-run", "--fail-on-drift",
                            "--candidate-dir", str(cand_dir), "--no-dashboard"])
            self.assertEqual(ret, 1)
            data = json.loads((cand_dir / "dispatch.json").read_text(encoding="utf-8"))
            self.assertTrue(data["dispatch_11"])

    def test_probe_accepted_commit_reachable_mocked(self):
        from v2.watch.cli import probe_accepted_commit_reachable
        sha = "a" * 40
        with patch("v2.watch.cli.subprocess.run",
                   return_value=MagicMock(returncode=0)) as run:
            self.assertTrue(probe_accepted_commit_reachable("https://example.invalid/r.git", sha))
            fetch_args = run.call_args_list[-1].args[0]
            self.assertIn("fetch", fetch_args)
            self.assertIn(sha, fetch_args)
        with patch("v2.watch.cli.subprocess.run",
                   return_value=MagicMock(returncode=128)):
            self.assertFalse(probe_accepted_commit_reachable("https://example.invalid/r.git", sha))
        # Malformed identity never reaches the network.
        with patch("v2.watch.cli.subprocess.run") as run:
            self.assertFalse(probe_accepted_commit_reachable("", "not-a-sha"))
            run.assert_not_called()

    def test_probe_accepted_reachability_warnings(self):
        from v2.watch.cli import probe_accepted_reachability
        state = {"sources": {"authoritative": {
            sid: {"repository": f"https://example.invalid/{sid}.git", "commit": "b" * 40}
            for sid in ("backslashxx_kernelsu", "susfs_sultan", "susfs_gki")}}}
        warnings = probe_accepted_reachability(
            state, probe=lambda repo, commit: "susfs_gki" not in repo)
        self.assertEqual([sid for sid, _ in warnings], ["susfs_gki"])
        self.assertIn("not reachable", warnings[0][1])
        # Filtered probe only checks the filtered source.
        self.assertEqual(probe_accepted_reachability(
            state, source_filter="susfs_sultan", probe=lambda repo, commit: True), ())

    def test_cli_unreachable_accepted_escalates_and_fails(self):
        from v2.watch.cli import main
        import tempfile
        report = WatchReport(
            results=(self._result("susfs_gki", WatchClassification.NO_CHANGE),),
            timestamp="2026-10-14T00:00:00Z")
        warning = ("susfs_gki", "susfs_gki: accepted commit x is not reachable")
        with tempfile.TemporaryDirectory() as td, \
             patch("v2.watch.checker.UpstreamWatcher.run_all", return_value=report), \
             patch("v2.watch.cli.probe_accepted_reachability", return_value=(warning,)), \
             patch("v2.watch.cli.escalate_issue",
                   return_value="https://example.invalid/issues/1") as escalate, \
             patch("v2.watch.cli.close_resolved_issues", return_value=[]):
            ret = main(["--source", "susfs_gki", "--escalate", "--fail-on-drift",
                        "--candidate-dir", td, "--no-dashboard"])
        self.assertEqual(ret, 1)
        escalate.assert_called_once()
        synthetic = escalate.call_args.args[0]
        self.assertEqual(synthetic.source_id, "susfs_gki")
        self.assertEqual(synthetic.classification, WatchClassification.SOURCE_IDENTITY_ERROR)


if __name__ == "__main__":
    unittest.main()


class LedgerWritebackTests(unittest.TestCase):
    """Module B: production-side ledger write-back, key echo, D5 clear."""

    KEY = "ab" * 32
    OLD, NEW = "1" * 40, "2" * 40

    def _state(self, ledger=()):
        return {"dispatch_ledger": list(ledger),
                "sources": {"authoritative": {
                    "backslashxx_kernelsu": {"commit": self.OLD},
                    "susfs_sultan": {"commit": self.OLD},
                    "susfs_gki": {"commit": self.OLD}}}}

    def _failures(self, n=2, source="backslashxx_kernelsu", key=None):
        return [{"idempotency_key": key or self.KEY, "source_id": source,
                 "old_commit": self.OLD, "new_commit": self.NEW,
                 "result": "failure", "run_id": str(i)} for i in range(n)]

    def test_outcome_entry_records_key_source_commits_run(self):
        from v2.watch.ledger import append_entries, plan_ledger_entries
        entries = plan_ledger_entries(
            self._state(), [{"source_id": "backslashxx_kernelsu",
                             "idempotency_key": self.KEY,
                             "old_commit": self.OLD, "new_commit": self.NEW}],
            "success", run_id="42", workflow="gen11",
            recorded_at="2026-12-17T00:00:00Z")
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual((e["idempotency_key"], e["source_id"], e["result"],
                          e["old_commit"], e["new_commit"], e["run_id"]),
                         (self.KEY, "backslashxx_kernelsu", "success",
                          self.OLD, self.NEW, "42"))
        state, changed = append_entries(self._state(), entries)
        self.assertTrue(changed)
        self.assertEqual(state["dispatch_ledger"], entries)
        # Retry of same ledger job dedupes; other state fields untouched.
        state2, changed2 = append_entries(state, entries)
        self.assertFalse(changed2)
        self.assertEqual(state2["sources"], self._state()["sources"])

    def test_failure_entries_open_circuit_and_success_resets(self):
        from v2.watch.checker import circuit_open, dispatch_failure_count
        from v2.watch.ledger import append_entries, plan_ledger_entries
        state = self._state()
        record = [{"source_id": "backslashxx_kernelsu",
                   "idempotency_key": self.KEY,
                   "old_commit": self.OLD, "new_commit": self.NEW}]
        for run in ("1", "2"):
            entries = plan_ledger_entries(state, record, "failure", run_id=run)
            state, _ = append_entries(state, entries)
        self.assertEqual(dispatch_failure_count(state["dispatch_ledger"], self.KEY), 2)
        self.assertTrue(circuit_open(state["dispatch_ledger"], self.KEY))
        entries = plan_ledger_entries(state, record, "success", run_id="3")
        state, _ = append_entries(state, entries)
        self.assertEqual(dispatch_failure_count(state["dispatch_ledger"], self.KEY), 0)
        self.assertFalse(circuit_open(state["dispatch_ledger"], self.KEY))

    def test_manual_no_key_dispatch_clears_only_in_scope_source(self):
        from v2.watch.checker import circuit_open
        from v2.watch.ledger import append_entries, plan_ledger_entries
        ledger = self._failures() + self._failures(source="susfs_gki", key="cd" * 32)
        state = self._state(ledger)
        # Watcher Patch 51 dispatch for Sultan only: GKI neither recorded nor cleared.
        entries = plan_ledger_entries(state, [
            {"source_id": "susfs_sultan", "idempotency_key": self.KEY,
             "old_commit": self.OLD, "new_commit": self.NEW},
            {"source_id": "susfs_gki", "idempotency_key": "",
             "old_commit": self.OLD, "new_commit": ""}], "failure", run_id="9")
        self.assertEqual([(e["source_id"], e["result"]) for e in entries],
                         [("susfs_sultan", "failure")])
        # Manual keyless/override-less dispatch clears both covered sources.
        entries = plan_ledger_entries(state, [
            {"source_id": "susfs_sultan", "idempotency_key": "",
             "old_commit": self.OLD, "new_commit": ""},
            {"source_id": "susfs_gki", "idempotency_key": "",
             "old_commit": self.OLD, "new_commit": ""}], "success", run_id="10")
        self.assertEqual([(e["source_id"], e["result"]) for e in entries],
                         [("susfs_gki", "cleared")])  # sultan has no failures
        state, changed = append_entries(state, entries)
        self.assertTrue(changed)
        self.assertFalse(circuit_open(state["dispatch_ledger"], "cd" * 32))
        # Manual gen11 dispatch (no key, explicit commit) clears xxKSU.
        entries = plan_ledger_entries(self._state(self._failures()), [
            {"source_id": "backslashxx_kernelsu", "idempotency_key": "",
             "old_commit": self.OLD, "new_commit": self.NEW}], "failure", run_id="11")
        self.assertEqual([e["result"] for e in entries], ["cleared"])
        # Explicit clear with a key: outcome first, then cleared.
        entries = plan_ledger_entries(self._state(self._failures()), [
            {"source_id": "backslashxx_kernelsu", "idempotency_key": self.KEY,
             "old_commit": self.OLD, "new_commit": self.NEW}],
            "failure", clear_requested=True, run_id="12")
        self.assertEqual([e["result"] for e in entries], ["failure", "cleared"])

    def test_manual_noop_without_failures_writes_nothing(self):
        from v2.watch.ledger import append_entries, plan_ledger_entries
        entries = plan_ledger_entries(self._state(), [
            {"source_id": "backslashxx_kernelsu", "idempotency_key": "",
             "old_commit": self.OLD, "new_commit": ""}], "success", run_id="1")
        self.assertEqual(entries, [])
        _, changed = append_entries(self._state(), entries)
        self.assertFalse(changed)

    def test_ledger_prunes_and_validates(self):
        from v2.watch.ledger import MAX_LEDGER_ENTRIES, append_entries, plan_ledger_entries
        state = self._state(self._failures(MAX_LEDGER_ENTRIES + 5))
        entries = plan_ledger_entries(state, [
            {"source_id": "backslashxx_kernelsu", "idempotency_key": self.KEY,
             "old_commit": self.OLD, "new_commit": self.NEW}], "success", run_id="x")
        state, _ = append_entries(state, entries)
        self.assertEqual(len(state["dispatch_ledger"]), MAX_LEDGER_ENTRIES)
        self.assertEqual(state["dispatch_ledger"][-1]["result"], "success")
        for bad in ({"source_id": "nope", "idempotency_key": self.KEY},
                    {"source_id": "susfs_gki", "idempotency_key": "zz"},
                    {"source_id": "susfs_gki", "idempotency_key": self.KEY,
                     "new_commit": "master"}):
            with self.assertRaises(ValueError):
                plan_ledger_entries(self._state(), [bad], "success")

    def test_ledger_cli_writes_state_file_only(self):
        import tempfile
        from v2.watch.ledger import main as ledger_main
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".github").mkdir()
            state_path = root / ".github/upstream-state.json"
            state_path.write_text(json.dumps(self._state(), indent=2, sort_keys=True) + "\n")
            rc = ledger_main(["--repo-root", str(root), "--result", "failure",
                              "--record", f"backslashxx_kernelsu:{self.KEY}:{self.NEW}",
                              "--run-id", "7", "--workflow", "gen11"])
            self.assertEqual(rc, 0)
            data = json.loads(state_path.read_text())
            self.assertEqual(len(data["dispatch_ledger"]), 1)
            entry = data["dispatch_ledger"][0]
            self.assertEqual((entry["old_commit"], entry["new_commit"], entry["result"]),
                             (self.OLD, self.NEW, "failure"))
            self.assertEqual(data["sources"], self._state()["sources"])
            # Keyless manual run with uncleared failure appends cleared.
            rc = ledger_main(["--repo-root", str(root), "--result", "success",
                              "--record", "backslashxx_kernelsu::",
                              "--run-id", "8", "--workflow", "gen11"])
            self.assertEqual(rc, 0)
            data = json.loads(state_path.read_text())
            self.assertEqual([e["result"] for e in data["dispatch_ledger"]],
                             ["failure", "cleared"])

    def test_workflows_echo_key_and_wire_ledger(self):
        import datetime
        from v2.watch.checker import duplicate_dispatch_suppressed
        gen11 = (REPO_ROOT / ".github/workflows/generate-11-ksu-patch.yml").read_text()
        gen51 = (REPO_ROOT / ".github/workflows/generate-51-kernel-patches.yml").read_text()
        watch = (REPO_ROOT / ".github/workflows/upstream-watch.yml").read_text()
        # run-name carries the key(s) into displayTitle, which is exactly
        # what duplicate_dispatch_suppressed parses.
        self.assertIn("run-name:", gen11)
        self.assertIn("${{ inputs.idempotency_key }}", gen11)
        self.assertIn("${{ inputs.sultan_idempotency_key }}", gen51)
        self.assertIn("${{ inputs.gki_idempotency_key }}", gen51)
        title = f"11 Patch xxKSU {self.KEY}"
        now = datetime.datetime(2026, 12, 17, tzinfo=datetime.timezone.utc)
        runs = [{"createdAt": "2026-12-16T12:00:00Z", "status": "completed",
                 "conclusion": "failure", "displayTitle": title}]
        self.assertTrue(duplicate_dispatch_suppressed(runs, self.KEY, now=now))
        # Watcher透传 keys; production ledger jobs run on success or failure.
        self.assertIn("idempotency_key={key}", watch)
        self.assertIn("sultan_idempotency_key", watch)
        self.assertIn("gki_idempotency_key", watch)
        for text in (gen11, gen51):
            self.assertIn("record_dispatch_ledger:", text)
            self.assertIn("v2.watch.ledger", text)
            self.assertIn("clear_circuit_breaker", text)
            self.assertNotIn("ref: main", text)
